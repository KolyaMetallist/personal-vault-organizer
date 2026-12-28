"""Import selected Google Drive folders or files into the vault inbox via `rclone`.

`gdrive-audit` walks the whole Drive. This module copies only the Drive paths the
user chose into `<vault_root>/00_INBOX/gdrive_import_<date>/`, keeping the Drive
folder structure, so the regular `intake` can scan and plan them. Ordinary files
keep their Drive modification date and are verified against Drive's MD5; Google
Docs, Sheets and Slides are exported (docx/xlsx/pdf) and stamped with the
document's Drive modification date instead of the export time. Drive is only read,
existing local files are never overwritten, and nothing is ever deleted.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

from scripts.core import common

EXPORT_FORMATS = "docx,xlsx,pdf"
_RCLONE_FLAGS = ("--drive-export-formats", EXPORT_FORMATS, "--drive-skip-shortcuts")


class GdriveImportError(Exception):
    """Raised for an invalid request or a failed `rclone` call."""


@dataclass
class ImportItem:
    """One Drive file selected for import.

    Attributes:
        drive_path: Path of the file on Drive, relative to the remote root.
        kind: `binary` for an ordinary file, `google_native` for an exported Doc/Sheet/Slide.
        size: Drive size in bytes; -1 for native documents.
        md5: Drive MD5 for ordinary files, else None.
        mod_time: Drive modification time (RFC 3339).
        local_path: Destination under the import folder.
        duplicate_name: True if Drive holds several files with this exact path.
    """

    drive_path: str
    kind: str
    size: int
    md5: str | None
    mod_time: str
    local_path: Path
    duplicate_name: bool = False


@dataclass
class CopyGroup:
    """One `rclone copy` call: a Drive folder and, for single files, the names to take."""

    remote_dir: str
    dest_dir: Path
    names: list[str] | None = None


@dataclass
class ImportPlan:
    """Everything `gdrive-import` would copy, built from a read-only Drive listing."""

    dest_root: Path
    groups: list[CopyGroup] = field(default_factory=list)
    items: list[ImportItem] = field(default_factory=list)

    @property
    def known_bytes(self) -> int:
        """Total Drive size of ordinary files; native exports have no size beforehand."""
        return sum(item.size for item in self.items if item.size > 0)


def _run_rclone(args: list[str]) -> str:
    """Run `rclone` and return its stdout.

    Args:
        args: Full argument list starting with `rclone`.

    Returns:
        Captured standard output.

    Raises:
        GdriveImportError: If rclone cannot be started or exits non-zero.
    """
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise GdriveImportError(f"could not run rclone: {exc}") from exc
    if result.returncode != 0:
        raise GdriveImportError(f"rclone {args[1]} failed: {result.stderr.strip()[-500:]}")
    return result.stdout


def _normalize_drive_path(raw: str) -> str:
    """Validate a user-supplied Drive path and return it without surrounding slashes.

    Raises:
        GdriveImportError: If the path is empty or contains `..` segments.
    """
    path = raw.strip().strip("/")
    if not path or ".." in PurePosixPath(path).parts:
        raise GdriveImportError(f"invalid Drive path {raw!r}")
    return path


def _item(entry: dict, drive_path: str, local_path: Path) -> ImportItem:
    """Build an `ImportItem` from one `rclone lsjson` entry; exports have no size or MD5."""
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
    """List the selected Drive paths read-only and work out where each file goes.

    Args:
        remote: Name of the configured rclone Drive remote.
        drive_paths: Folders or files relative to the remote root, e.g. `Medical`.
        dest_root: Import folder, e.g. `<vault_root>/00_INBOX/gdrive_import_2026-12-27`.
        rclone_args: Extra global rclone flags, e.g. from `common.rclone_password_args`.

    Returns:
        The import plan.

    Raises:
        GdriveImportError: On an invalid path or an rclone failure.
    """
    plan = ImportPlan(dest_root=dest_root)
    for raw in drive_paths:
        path = _normalize_drive_path(raw)
        stat = json.loads(
            _run_rclone(["rclone", "lsjson", "--hash", "--stat", f"{remote}:{path}", *_RCLONE_FLAGS, *rclone_args])
        )
        if stat.get("IsDir"):
            dest_dir = dest_root / path
            entries = json.loads(
                _run_rclone(
                    ["rclone", "lsjson", "--hash", "-R", "--files-only", f"{remote}:{path}", *_RCLONE_FLAGS, *rclone_args]
                )
            )
            plan.groups.append(CopyGroup(remote_dir=path, dest_dir=dest_dir))
            plan.items.extend(_item(e, f"{path}/{e['Path']}", dest_dir / e["Path"]) for e in entries)
        else:
            parent = str(PurePosixPath(path).parent)
            parent = "" if parent == "." else parent
            dest_dir = dest_root / parent if parent else dest_root
            name = str(stat["Name"])
            plan.groups.append(CopyGroup(remote_dir=parent, dest_dir=dest_dir, names=[name]))
            plan.items.append(_item(stat, f"{parent}/{name}" if parent else name, dest_dir / name))

    counts = Counter(item.drive_path for item in plan.items)
    for item in plan.items:
        item.duplicate_name = counts[item.drive_path] > 1
    return plan


def _verify_item(item: ImportItem) -> tuple[bool, str]:
    """Check one copied item and stamp native exports with their Drive date.

    Returns:
        `(verified, note)`.
    """
    if item.duplicate_name:
        return False, "several Drive files share this path; only one could be copied - review manually"
    if not item.local_path.is_file():
        return False, "missing after copy"
    if item.kind == "binary":
        if item.local_path.stat().st_size != item.size or common.md5_file(item.local_path) != item.md5:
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
    """Copy the planned files, verify them and write a private ledger.

    Args:
        plan: Plan from `build_import_plan`.
        remote: Name of the configured rclone Drive remote.
        ledger_path: New private JSON report (`0600`) listing every item's outcome.
        rclone_args: Extra global rclone flags.

    Returns:
        Ledger entries, one per planned item.

    Raises:
        GdriveImportError: If an rclone copy fails.
        InsufficientDiskSpaceError: If the vault volume lacks space for the known size.
    """
    common.disk_space_guard(plan.dest_root, plan.known_bytes + 100 * 1024 * 1024, label="gdrive-import")
    for group in plan.groups:
        group.dest_dir.mkdir(parents=True, exist_ok=True)
        args = ["rclone", "copy", f"{remote}:{group.remote_dir}", str(group.dest_dir), "--ignore-existing"]
        if group.names is None:
            _run_rclone([*args, *_RCLONE_FLAGS, *rclone_args])
            continue
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as handle:
            handle.write("".join(f"{name}\n" for name in group.names))
            list_path = handle.name
        try:
            _run_rclone([*args, "--files-from-raw", list_path, *_RCLONE_FLAGS, *rclone_args])
        finally:
            os.unlink(list_path)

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
    common.ensure_parent_dir(ledger_path)
    fd = os.open(ledger_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"dest_root": str(plan.dest_root), "items": ledger}, handle, ensure_ascii=False, indent=1)
    return ledger
