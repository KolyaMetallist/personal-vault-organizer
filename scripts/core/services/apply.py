"""Lays out planned files under the vault root (`vault apply`)."""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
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


def _copy_regular_file_at(source_fd: int, entry_name: str, dest: Path, created_files: list[Path]) -> None:
    """Copy one regular file relative to `source_fd` without following symlinks."""
    try:
        src_fd = os.open(
            entry_name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            dir_fd=source_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise fs_safe.UnsafePathError(f"Refusing a bundle that contains a symlink: {entry_name}") from exc
        raise
    dst_fd = -1
    try:
        src_stat = os.fstat(src_fd)
        if not stat.S_ISREG(src_stat.st_mode):
            raise fs_safe.UnsafePathError(f"Refusing a non-regular bundle entry: {entry_name}")
        dst_fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created_files.append(dest)
        with os.fdopen(src_fd, "rb") as src_handle, os.fdopen(dst_fd, "wb") as dst_handle:
            src_fd = -1
            dst_fd = -1
            shutil.copyfileobj(src_handle, dst_handle)
            with suppress(OSError):
                os.utime(dst_handle.fileno(), ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
            with suppress(OSError):
                os.fchmod(dst_handle.fileno(), stat.S_IMODE(src_stat.st_mode))
    finally:
        if dst_fd != -1:
            os.close(dst_fd)
        if src_fd != -1:
            os.close(src_fd)


def _copy_dir_tree_no_symlinks(
    source_fd: int,
    dest_dir: Path,
    created_files: list[Path],
    created_dirs: list[Path],
    dir_metadata: list[tuple[Path, os.stat_result]],
) -> None:
    """Recursively copy real directories and regular files via `source_fd`."""
    src_stat = os.fstat(source_fd)
    with os.scandir(source_fd) as entries:
        for entry in entries:
            child_stat = os.stat(entry.name, dir_fd=source_fd, follow_symlinks=False)
            if stat.S_ISLNK(child_stat.st_mode):
                raise fs_safe.UnsafePathError(f"Refusing a bundle that contains a symlink: {entry.name}")
            target = dest_dir / entry.name
            if stat.S_ISDIR(child_stat.st_mode):
                try:
                    child_fd = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_fd
                    )
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise fs_safe.UnsafePathError(
                            f"Refusing a bundle that contains a symlink: {entry.name}"
                        ) from exc
                    raise
                try:
                    target.mkdir(mode=0o700)
                    created_dirs.append(target)
                    _copy_dir_tree_no_symlinks(child_fd, target, created_files, created_dirs, dir_metadata)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(child_stat.st_mode):
                _copy_regular_file_at(source_fd, entry.name, target, created_files)
            else:
                raise fs_safe.UnsafePathError(f"Refusing a non-regular bundle entry: {entry.name}")
    dir_metadata.append((dest_dir, src_stat))


def _cleanup_staged_bundle(created_files: list[Path], created_dirs: list[Path], staging_dir: Path) -> None:
    """Remove only files and directories created in the isolated staging directory."""
    for directory in created_dirs:
        with suppress(OSError):
            os.chmod(directory, 0o700)
    for file_path in reversed(created_files):
        with suppress(OSError):
            os.unlink(file_path)
    for directory in reversed(created_dirs):
        with suppress(OSError):
            os.rmdir(directory)
    with suppress(OSError):
        os.rmdir(staging_dir)


def _copy_folder_bundle(source: Path, dest: Path) -> None:
    """Stage an opaque folder bundle without symlinks and move it into `dest` exclusively."""
    if source.is_symlink():
        raise fs_safe.UnsafePathError(f"Refusing a symlinked bundle: {source}")
    try:
        source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise fs_safe.UnsafePathError(f"Refusing a symlinked bundle: {source}") from exc
        raise

    created_files: list[Path] = []
    created_dirs: list[Path] = []
    dir_metadata: list[tuple[Path, os.stat_result]] = []
    staging_dir: Path | None = None
    moved = False
    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".vault-bundle-", dir=dest.parent))
        staged = staging_dir / "bundle"
        staged.mkdir(mode=0o700)
        created_dirs.append(staged)
        _copy_dir_tree_no_symlinks(source_fd, staged, created_files, created_dirs, dir_metadata)
        for path, src_stat in dir_metadata:
            with suppress(OSError):
                os.utime(path, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
            if path != staged:
                with suppress(OSError):
                    os.chmod(path, stat.S_IMODE(src_stat.st_mode))
        fs_safe.exclusive_move(staged, dest)
        moved = True
    except BaseException:
        if staging_dir is not None and not moved:
            _cleanup_staged_bundle(created_files, created_dirs, staging_dir)
        raise
    finally:
        os.close(source_fd)

    root_stat = dir_metadata[-1][1]
    with suppress(OSError):
        os.utime(dest, ns=(root_stat.st_atime_ns, root_stat.st_mtime_ns))
    with suppress(OSError):
        os.chmod(dest, stat.S_IMODE(root_stat.st_mode))
    if staging_dir is not None:
        with suppress(OSError):
            staging_dir.rmdir()


def _copy_ordinary_file(row: db.FileRecord, dest: Path, mode: str, notes: list[str]) -> bool:
    """Stage one ordinary file via APFS clone or verified copy, then move it to `dest` exclusively."""
    source = Path(row.source_path)
    staging_dir = Path(tempfile.mkdtemp(prefix=".vault-copy-", dir=dest.parent))
    staged = staging_dir / "file"
    moved = False
    cloned = False

    try:
        if mode == "clone" and common.is_same_volume(source, dest):
            try:
                result = subprocess.run(
                    ["cp", "-c", "-p", str(source), str(staged)],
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
                with suppress(FileNotFoundError):
                    staged.unlink()

        if not cloned:
            shutil.copy2(source, staged)
            actual_sha256 = common.sha256_file(staged)
            if actual_sha256 != row.sha256:
                notes.append(
                    f"ERROR: integrity mismatch for {row.source_path} -> {dest}: "
                    f"expected sha256 {row.sha256}, got {actual_sha256}."
                )
                return False

        fs_safe.exclusive_move(staged, dest)
        moved = True
        return True
    finally:
        if not moved:
            with suppress(FileNotFoundError):
                staged.unlink()
        with suppress(OSError):
            staging_dir.rmdir()


def _preserve_birthtime(dest: Path, created_at_orig: str | None) -> bool:
    """Best-effort restore of original creation date on `dest` via `SetFile -d`."""
    if not created_at_orig:
        return False
    try:
        parsed = datetime.fromisoformat(created_at_orig)
    except ValueError:
        return False
    return common.set_birthtime(dest, parsed)
