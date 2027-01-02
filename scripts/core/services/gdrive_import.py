"""Import selected Google Drive folders or files into the vault inbox via `rclone`."""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from scripts.core.infra import common, fs_safe

EXPORT_FORMATS = "docx,xlsx,pdf"
_RCLONE_FLAGS = ("--drive-export-formats", EXPORT_FORMATS, "--drive-skip-shortcuts")


class GdriveImportError(Exception):
    """Raised for an invalid request or a failed `rclone` call."""


@dataclass
class ImportItem:
    """One Drive file selected for import."""

    drive_path: str
    kind: str
    size: int
    md5: str | None
    mod_time: str
    local_path: Path
    duplicate_name: bool = False


@dataclass
class CopyGroup:
    """One `rclone copy` invocation for files selected in the Drive listing."""

    remote_dir: str
    dest_dir: Path
    names: list[str]


@dataclass
class ImportPlan:
    """Planned Drive import before any bytes are copied."""

    dest_root: Path
    groups: list[CopyGroup] = field(default_factory=list)
    items: list[ImportItem] = field(default_factory=list)

    @property
    def known_bytes(self) -> int:
        """Total bytes of binary files with a known Drive size."""
        return sum(item.size for item in self.items if item.size > 0)


def _run_rclone(args: list[str]) -> str:
    """Run `rclone` and return stdout."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise GdriveImportError(f"could not run rclone: {exc}") from exc
    if result.returncode != 0:
        raise GdriveImportError(f"rclone {args[1]} failed: {result.stderr.strip()[-500:]}")
    return result.stdout


def _validate_drive_path(value: object, *, label: str) -> Path:
    """Validate a Drive path, including names written to the line-delimited file list."""
    try:
        path = fs_safe.validate_relative_path(value, label=label)
        for part in path.parts:
            fs_safe.validate_name_component(part, label=label)
    except fs_safe.UnsafePathError as exc:
        raise GdriveImportError(str(exc)) from exc
    return path


def _item(entry: dict, drive_path: str, local_path: Path) -> ImportItem:
    """Build an `ImportItem` from one `rclone lsjson` entry."""
    native = int(entry.get("Size", -1)) < 0 and not (entry.get("Hashes") or {}).get("md5")
    return ImportItem(
        drive_path=drive_path,
        kind="google_native" if native else "binary",
        size=int(entry.get("Size", -1)),
        md5=(entry.get("Hashes") or {}).get("md5"),
        mod_time=str(entry.get("ModTime", "")),
        local_path=local_path,
    )


def build_import_plan(
    remote: str, drive_paths: Sequence[str], dest_root: Path, rclone_args: Sequence[str] = ()
) -> ImportPlan:
    """List the selected Drive paths read-only and compute destination paths.

    Args:
        remote: Configured rclone Drive remote name.
        drive_paths: Folders or files relative to the remote root.
        dest_root: Local import destination folder.
        rclone_args: Extra global rclone flags.

    Returns:
        The planned import.

    Raises:
        GdriveImportError: On an invalid path or rclone failure.
    """
    plan = ImportPlan(dest_root=dest_root)
    for raw in drive_paths:
        relative = _validate_drive_path(raw.strip().strip("/"), label="Drive selection")
        path = relative.as_posix()
        stat = json.loads(
            _run_rclone(["rclone", "lsjson", "--hash", "--stat", f"{remote}:{path}", *_RCLONE_FLAGS, *rclone_args])
        )
        if stat.get("IsDir"):
            dest_dir = dest_root / relative
            entries = json.loads(
                _run_rclone(
                    ["rclone", "lsjson", "--hash", "-R", "--files-only", f"{remote}:{path}", *_RCLONE_FLAGS, *rclone_args]
                )
            )
            names = []
            for entry in entries:
                listed = _validate_drive_path(entry.get("Path"), label="Drive listing Path")
                names.append(listed.as_posix())
                plan.items.append(_item(entry, (relative / listed).as_posix(), dest_dir / listed))
            plan.groups.append(CopyGroup(remote_dir=path, dest_dir=dest_dir, names=names))
        else:
            parent = "" if relative.parent == Path(".") else relative.parent.as_posix()
            dest_dir = dest_root / relative.parent
            try:
                name = fs_safe.validate_name_component(stat.get("Name"), label="Drive listing Name")
            except fs_safe.UnsafePathError as exc:
                raise GdriveImportError(str(exc)) from exc
            plan.groups.append(CopyGroup(remote_dir=parent, dest_dir=dest_dir, names=[name]))
            plan.items.append(_item(stat, (relative.parent / name).as_posix(), dest_dir / name))

    counts = Counter(item.drive_path for item in plan.items)
    for item in plan.items:
        item.duplicate_name = counts[item.drive_path] > 1
    return plan


def _verify_item(item: ImportItem) -> tuple[bool, str]:
    """Check one copied item and stamp native exports with their Drive date."""
    if item.duplicate_name:
        return False, "several Drive files share this path; only one could be copied - review manually"
    try:
        current = fs_safe.stat_regular_file_no_symlink(item.local_path)
    except FileNotFoundError:
        return False, "missing after copy"
    except OSError as exc:
        return False, f"could not verify local file: {exc}"
    if item.kind == "binary":
        if current.st_size != item.size or common.md5_file(item.local_path) != item.md5:
            return False, "differs from Drive (existing local file kept, or copy incomplete)"
        return True, ""
    if item.mod_time:
        try:
            when = datetime.fromisoformat(item.mod_time.replace("Z", "+00:00"))
        except ValueError:
            return True, "unparseable Drive date; export time kept"
        common.set_file_times(item.local_path, when)
    return True, ""


def execute_import(
    plan: ImportPlan, remote: str, ledger_path: Path, rclone_args: Sequence[str] = ()
) -> list[dict]:
    """Copy planned files, verify them, and write a private ledger (`0600`).

    Args:
        plan: Plan from `build_import_plan`.
        remote: Configured rclone Drive remote name.
        ledger_path: New private JSON report path.
        rclone_args: Extra global rclone flags.

    Returns:
        Ledger entries, one per planned item.

    Raises:
        GdriveImportError: If a destination is unsafe or an rclone copy fails.
        OSError: If writing the file list or private ledger fails.
        InsufficientDiskSpaceError: If the vault volume lacks free space.
    """
    for item in plan.items:
        try:
            with suppress(FileNotFoundError):
                fs_safe.stat_regular_file_no_symlink(item.local_path)
        except OSError as exc:
            raise GdriveImportError(f"unsafe destination {item.local_path}: {exc}") from exc
    common.disk_space_guard(plan.dest_root, plan.known_bytes + 100 * 1024 * 1024, label="gdrive-import")
    for group in plan.groups:
        try:
            fs_safe.ensure_directory_no_symlink(group.dest_dir)
        except OSError as exc:
            raise GdriveImportError(f"unsafe destination directory {group.dest_dir}: {exc}") from exc
        if not group.names:
            continue
        args = ["rclone", "copy", f"{remote}:{group.remote_dir}", str(group.dest_dir), "--ignore-existing"]
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt") as handle:
            handle.write("".join(f"{name}\n" for name in group.names))
            handle.flush()
            _run_rclone([*args, "--files-from-raw", handle.name, *_RCLONE_FLAGS, *rclone_args])

    ledger = []
    for item in plan.items:
        verified, note = _verify_item(item)
        ledger.append(
            {
                "drive_path": item.drive_path,
                "kind": item.kind,
                "drive_mod_time": item.mod_time,
                "drive_md5": item.md5,
                "local_path": str(item.local_path),
                "verified": verified,
                "note": note,
            }
        )
    fs_safe.write_new_private_json(
        ledger_path,
        {"dest_root": str(plan.dest_root), "items": ledger},
        indent=1,
        trailing_newline=False,
    )
    return ledger
