"""Lays out planned files under the vault root (`vault apply`)."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.core.domain.enums import FileStatus
from scripts.core.infra import common, db, fs_safe


@dataclass
class ApplyStats:
    """Outcome of one `apply_plan` run."""

    planned: int
    applied: int
    skipped_duplicates: int
    bytes_copied: int
    mode: str
    errors: list[str]


def _verify_sources_before_apply(rows: list[db.FileRecord]) -> str | None:
    """Verify every non-directory planned source still matches its scan digest."""
    for row in rows:
        if _is_folder_bundle(row):
            continue
        try:
            actual_sha256 = common.sha256_file(Path(row.source_path))
        except OSError as exc:
            return f"ERROR: cannot verify source before applying: {row.source_path}: {exc}"
        if not row.sha256 or actual_sha256 != row.sha256:
            return f"ERROR: source changed since scan; rescan and replan before applying: {row.source_path}"
    return None


def apply_plan(
    conn: sqlite3.Connection, config: common.VaultConfigInput, mode: str = "clone", execute: bool = False
) -> ApplyStats:
    """Copy every `planned` file to its destination under the vault root.

    Args:
        conn: Open database connection.
        config: Loaded `config.local.yaml` mapping.
        mode: `"clone"` to prefer APFS copy-on-write clone, or `"copy"`.
        execute: If False, dry-run without writing files.

    Returns:
        Aggregated statistics for this run.

    Raises:
        InsufficientDiskSpaceError: If the target volume lacks free space.
    """
    vault_root = common.get_vault_root(config)
    rows = list(db.iter_all(conn, status=FileStatus.PLANNED.value))
    skipped_duplicates = db.count_by_status(conn).get(FileStatus.DUPLICATE.value, 0)
    blocked = db.suppressed_record_ids(conn)
    if any(row.id in blocked for row in rows):
        return ApplyStats(
            planned=len(rows),
            applied=0,
            skipped_duplicates=skipped_duplicates,
            bytes_copied=0,
            mode=mode,
            errors=["ERROR: plan contains content blocked by a deletion; run plan again before applying."],
        )
    if execute and db.has_suppressed_content(conn):
        error = _verify_sources_before_apply(rows)
        if error:
            return ApplyStats(
                planned=len(rows),
                applied=0,
                skipped_duplicates=skipped_duplicates,
                bytes_copied=0,
                mode=mode,
                errors=[error],
            )

    total_bytes = sum(row.size_bytes for row in rows)
    common.disk_space_guard(vault_root, total_bytes, label="apply")

    stats = ApplyStats(
        planned=len(rows),
        applied=0,
        skipped_duplicates=skipped_duplicates,
        bytes_copied=0,
        mode=mode,
        errors=[],
    )

    claimed: dict[Path, int] = {}
    birthtime_skipped = 0

    for row in rows:
        try:
            dest = _resolve_destination(row, vault_root, claimed, stats.errors)
            if dest is None:
                continue
            with suppress(FileNotFoundError):
                fs_safe.stat_regular_file_no_symlink(dest)
                stats.errors.append(f"ERROR: destination already exists; refusing to overwrite: {dest}")
                continue
            if not execute:
                stats.applied += 1
                stats.bytes_copied += row.size_bytes
                continue
            fs_safe.ensure_directory_no_symlink(dest.parent)
            if _is_folder_bundle(row):
                _copy_folder_bundle(Path(row.source_path), dest)
                copied_ok = True
            else:
                copied_ok = _copy_ordinary_file(row, dest, mode, stats.errors)
        except (fs_safe.UnsafePathError, OSError) as exc:
            stats.errors.append(f"ERROR: failed to apply {row.source_path}: {exc}")
            continue

        if not copied_ok:
            continue

        if not _preserve_birthtime(dest, row.created_at_orig):
            birthtime_skipped += 1

        db.update_fields(conn, row.id, status=FileStatus.APPLIED.value, target_file_name=dest.name)
        stats.applied += 1
        stats.bytes_copied += row.size_bytes

    if birthtime_skipped:
        stats.errors.append(
            f"NOTE: birthtime preservation skipped for {birthtime_skipped} file(s); only "
            "modification time was preserved. This is a known macOS limitation - there is no "
            "standard-library way to set st_birthtime, and the SetFile command (Xcode command "
            "line tools) was unavailable."
        )

    return stats


def _resolve_destination(
    row: db.FileRecord,
    vault_root: Path,
    claimed: dict[Path, int],
    notes: list[str],
) -> Path | None:
    """Compute a row's destination path, breaking safe collisions deterministically."""
    folder = row.target_rel_path
    if folder == ".":
        dest_dir = vault_root
    else:
        dest_dir = vault_root / fs_safe.validate_relative_path(folder, label="indexed destination folder")
    name = fs_safe.validate_name_component(row.target_file_name, label="indexed destination filename")
    dest = dest_dir / name

    if dest not in claimed or claimed[dest] == row.id:
        claimed[dest] = row.id
        return dest

    if row.is_signed_immutable:
        notes.append(
            f"ERROR: {row.source_path} is part of a signed, immutable bundle and collides "
            f"with another planned file at {dest}; it must not be renamed, so it was left "
            "unapplied this run. Resolve the collision manually (e.g. adjust rules.yaml)."
        )
        return None

    stem, dot, ext = name.rpartition(".")
    base_stem, suffix = (stem, f"{dot}{ext}") if dot else (name, "")
    source_id = fs_safe.validate_name_component(row.source_id, label="indexed source ID")
    disambiguated = dest_dir / f"{base_stem}__{source_id}{suffix}"
    attempt = 2
    while disambiguated in claimed and claimed[disambiguated] != row.id:
        disambiguated = dest_dir / f"{base_stem}__{source_id}_{attempt}{suffix}"
        attempt += 1

    notes.append(
        f"NOTE: {row.source_path} collides with another planned file at "
        f"{dest}; applied as {disambiguated.name} instead."
    )
    claimed[disambiguated] = row.id
    return disambiguated


def _is_folder_bundle(row: db.FileRecord) -> bool:
    """Check whether a planned row's source is a directory rather than a file."""
    return Path(row.source_path).is_dir()


def _reject_symlinks_in_tree(root: Path) -> None:
    """Refuse a directory tree that is, or contains, a symbolic link."""
    if root.is_symlink():
        raise fs_safe.UnsafePathError(f"Refusing a symlinked bundle: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            if Path(dirpath, name).is_symlink():
                raise fs_safe.UnsafePathError(f"Refusing a bundle that contains a symlink: {Path(dirpath, name)}")


def _copy_folder_bundle(source: Path, dest: Path) -> None:
    """Copy an opaque folder bundle without following or keeping any symbolic link."""
    _reject_symlinks_in_tree(source)
    shutil.copytree(source, dest, symlinks=True)
    try:
        _reject_symlinks_in_tree(dest)
    except fs_safe.UnsafePathError:
        shutil.rmtree(dest)
        raise


def _copy_ordinary_file(row: db.FileRecord, dest: Path, mode: str, notes: list[str]) -> bool:
    """Copy one ordinary file via APFS clone or verified `shutil.copy2`."""
    source = Path(row.source_path)
    cloned = False

    if mode == "clone" and common.is_same_volume(source, dest):
        try:
            result = subprocess.run(
                ["cp", "-c", "-p", str(source), str(dest)],
                capture_output=True,
                text=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"NOTE: APFS clone failed for {row.source_path} ({exc}); falling back to a regular copy.")
        else:
            if result.returncode == 0:
                cloned = True
            else:
                detail = result.stderr.strip() or "cp -c -p error"
                notes.append(
                    f"NOTE: APFS clone failed for {row.source_path} ({detail}); falling back to a regular copy."
                )

    if not cloned:
        shutil.copy2(source, dest)
        actual_sha256 = common.sha256_file(dest)
        if actual_sha256 != row.sha256:
            notes.append(
                f"ERROR: integrity mismatch for {row.source_path} -> {dest}: "
                f"expected sha256 {row.sha256}, got {actual_sha256}."
            )
            return False

    return True


def _preserve_birthtime(dest: Path, created_at_orig: str | None) -> bool:
    """Best-effort restore of original creation date on `dest` via `SetFile -d`."""
    if not created_at_orig:
        return False
    try:
        parsed = datetime.fromisoformat(created_at_orig)
    except ValueError:
        return False
    return common.set_birthtime(dest, parsed)
