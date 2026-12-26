"""Lays out planned files under the vault root (`vault apply`).

Every row this module touches was already classified by `plan`; `apply` only
decides *how* to copy bytes (APFS clone vs. verified copy) and *where*
exactly they land, defaulting to a dry run so a destructive mistake in the
plan can be inspected before anything is written. Source files are only ever
read from, never removed, renamed, or moved.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.core import common
from scripts.core import db

_SETFILE_DATE_FORMAT = "%m/%d/%Y %H:%M:%S"


@dataclass
class ApplyStats:
    """Outcome of one `apply_plan` run.

    Attributes:
        planned: Number of rows with status "planned" considered this run.
        applied: Number of rows successfully applied, or that would be
            applied in a dry run.
        skipped_duplicates: Number of rows with status "duplicate" in the
            database. These are never applied by design - a duplicate
            points at a canonical copy that is applied elsewhere.
        bytes_copied: Total bytes copied, or that would be copied in a dry
            run.
        mode: The apply mode that was requested, "clone" or "copy".
        errors: Human-readable notes, loudest first in severity but not in
            order: integrity mismatches, APFS-clone fallbacks, destination
            collisions, unresolvable signed-bundle collisions, and one
            aggregated birthtime-preservation note.
    """

    planned: int
    applied: int
    skipped_duplicates: int
    bytes_copied: int
    mode: str
    errors: list[str]


def apply_plan(conn: sqlite3.Connection, config: dict, mode: str = "clone", execute: bool = False) -> ApplyStats:
    """Copy every "planned" file to its destination under the vault root.

    A dry run (`execute=False`, the default) never touches the filesystem
    under the vault root - it only computes what would happen. The
    disk-space check still runs first in either case, so a dry run also
    warns about insufficient space.

    Args:
        conn: Open database connection.
        config: Loaded `config.local.yaml` mapping.
        mode: "clone" to prefer an APFS copy-on-write clone when the source
            and the vault share a volume (falling back to a verified copy
            otherwise), or "copy" to always use a verified copy.
        execute: If False, compute and report what would happen without
            writing anything. If True, perform the writes.

    Returns:
        Aggregated statistics for this run.

    Raises:
        InsufficientDiskSpaceError: If the vault's volume does not have
            enough free space for every planned file.
    """
    vault_root = common.get_vault_root(config)
    rows = list(db.iter_all(conn, status="planned"))
    blocked = db.suppressed_record_ids(conn)
    if any(row.id in blocked for row in rows):
        return ApplyStats(
            planned=len(rows), applied=0, skipped_duplicates=db.count_by_status(conn).get("duplicate", 0),
            bytes_copied=0, mode=mode,
            errors=["ERROR: plan contains content blocked by a deletion; run plan again before applying."],
        )
    if execute and conn.execute("SELECT 1 FROM suppressed_content LIMIT 1").fetchone():
        for row in rows:
            if _is_folder_bundle(row):
                continue
            try:
                actual_sha256 = common.sha256_file(Path(row.source_path))
            except OSError as exc:
                error = f"ERROR: cannot verify source before applying: {row.source_path}: {exc}"
                break
            if not row.sha256 or actual_sha256 != row.sha256:
                error = f"ERROR: source changed since scan; rescan and replan before applying: {row.source_path}"
                break
        else:
            error = None
        if error:
            return ApplyStats(
                planned=len(rows), applied=0, skipped_duplicates=db.count_by_status(conn).get("duplicate", 0),
                bytes_copied=0, mode=mode, errors=[error],
            )
    total_bytes = sum(row.size_bytes for row in rows)
    common.disk_space_guard(vault_root, total_bytes, label="apply")

    stats = ApplyStats(
        planned=len(rows),
        applied=0,
        skipped_duplicates=db.count_by_status(conn).get("duplicate", 0),
        bytes_copied=0,
        mode=mode,
        errors=[],
    )

    claimed: dict[Path, int] = {}
    birthtime_skipped = 0

    for row in rows:
        dest = _resolve_destination(row, vault_root, claimed, stats.errors)
        if dest is None:
            continue
        if dest.exists() or dest.is_symlink():
            stats.errors.append(f"ERROR: destination already exists; refusing to overwrite: {dest}")
            continue

        if not execute:
            stats.applied += 1
            stats.bytes_copied += row.size_bytes
            continue

        try:
            common.ensure_parent_dir(dest)
            if _is_folder_bundle(row):
                shutil.copytree(row.source_path, dest)
                copied_ok = True
            else:
                copied_ok = _copy_ordinary_file(row, dest, mode, stats.errors)
        except OSError as exc:
            stats.errors.append(f"ERROR: failed to apply {row.source_path} -> {dest}: {exc}")
            continue

        if not copied_ok:
            continue

        if not _preserve_birthtime(dest, row.created_at_orig):
            birthtime_skipped += 1

        # dest.name is the collision-disambiguated name on the rare row where one applied;
        # keeping target_file_name in sync keeps catalog/README generation truthful.
        db.update_fields(conn, row.id, status="applied", target_file_name=dest.name)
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
    """Compute a row's destination path, breaking collisions where it is safe to.

    `target_file_name` is set upstream (by `plan`) and is otherwise never
    changed here. The one exception is a collision between two *unrelated*
    planned rows that resolve to the same `target_rel_path`/`target_file_name`
    - the later row is disambiguated by inserting its `source_id` before the
    extension, trying `_2`, `_3`, ... after that if the same `source_id`
    collides more than once on the same name (e.g. several same-named room
    photos routed to one shared folder) - so no planned file is ever silently
    dropped or overwritten, no matter how many rows collide. A row that
    belongs to a signed, immutable bundle must never be renamed, so a
    collision involving one is left for a human to resolve instead.

    Args:
        row: Planned file record.
        vault_root: Root of the organized vault.
        claimed: Destinations already claimed earlier in this same run,
            mapped to the claiming row's id. Updated in place.
        notes: `ApplyStats.errors` list to append a collision note to.

    Returns:
        The destination path to use, or None if the collision cannot be
        resolved safely and the row must be skipped this run.
    """
    dest_dir = vault_root / row.target_rel_path
    dest = dest_dir / row.target_file_name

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

    stem, dot, ext = row.target_file_name.rpartition(".")
    base_stem, suffix = (stem, f"{dot}{ext}") if dot else (row.target_file_name, "")
    disambiguated = dest_dir / f"{base_stem}__{row.source_id}{suffix}"
    attempt = 2
    while disambiguated in claimed and claimed[disambiguated] != row.id:
        disambiguated = dest_dir / f"{base_stem}__{row.source_id}_{attempt}{suffix}"
        attempt += 1

    notes.append(
        f"NOTE: {row.source_path} collides with another planned file at "
        f"{dest_dir / row.target_file_name}; applied as {disambiguated.name} instead."
    )
    claimed[disambiguated] = row.id
    return disambiguated


def _is_folder_bundle(row: db.FileRecord) -> bool:
    """Check whether a planned row's source is a directory rather than a file.

    macOS can leave an `.asice` bundle "unpacked" into a folder of the same
    name; such a bundle is still represented by a single database row, but
    `source_path` then points at a directory that must be copied as one
    tree, not hashed or cloned like a single file.

    Args:
        row: Planned file record.

    Returns:
        True if `row.source_path` is a directory on disk.
    """
    return Path(row.source_path).is_dir()


def _copy_ordinary_file(row: db.FileRecord, dest: Path, mode: str, notes: list[str]) -> bool:
    """Copy one ordinary (non-bundle) planned file to `dest`.

    Prefers an APFS copy-on-write clone (`cp -c -p`) when `mode` is "clone"
    and the source and destination share a volume - a successful clone is
    already byte-identical, so it is not re-hashed. Any other path goes
    through `shutil.copy2` followed by a SHA-256 re-hash, since a plain copy
    (or a failed clone, for example on a non-APFS volume) deserves an
    explicit integrity check rather than trusting it silently.

    Args:
        row: Planned file record being applied.
        dest: Destination path to copy to.
        mode: Requested apply mode, "clone" or "copy".
        notes: `ApplyStats.errors` list to append a clone-fallback or
            integrity-mismatch note to.

    Returns:
        True if `dest` now holds a verified, correct copy of the source
        file; False if integrity verification failed, in which case the row
        must not be marked "applied".
    """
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
    """Best-effort: restore the original creation date on `dest` via `SetFile -d`.

    There is no standard-library way to set `st_birthtime` on macOS, so this
    shells out to the Xcode command line tools' `SetFile`, which may not be
    installed.

    Args:
        dest: Destination file or directory just written by `apply`.
        created_at_orig: ISO 8601 creation timestamp recorded at scan time.

    Returns:
        True if `SetFile` ran successfully; False if it is unavailable, the
        timestamp could not be parsed, or the command failed.
    """
    if not created_at_orig:
        return False
    try:
        parsed = datetime.fromisoformat(created_at_orig)
    except ValueError:
        return False
    try:
        result = subprocess.run(
            ["SetFile", "-d", parsed.strftime(_SETFILE_DATE_FORMAT), str(dest)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0
