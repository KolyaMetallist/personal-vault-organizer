"""Content-based duplicate detection across every scanned source."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from scripts.core.domain.enums import FileStatus
from scripts.core.infra import common, db

_IGNORED_TREE_NAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def _parse_created_at(value: str | None) -> datetime:
    """Parse `created_at_orig`, falling back to `datetime.max` when unusable."""
    if not value:
        return datetime.max
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.max


def _never_excluded(_record: db.FileRecord) -> bool:
    """Default exclusion predicate treating every copy as eligible for the vault."""
    return False


def _pick_canonical(
    records: list[db.FileRecord], is_excluded: Callable[[db.FileRecord], bool] = _never_excluded
) -> db.FileRecord:
    """Pick the canonical record of a same-sha256 group."""
    return min(
        records,
        key=lambda record: (is_excluded(record), _parse_created_at(record.created_at_orig), record.id),
    )


def mark_duplicates(
    conn: sqlite3.Connection, is_excluded: Callable[[db.FileRecord], bool] = _never_excluded
) -> int:
    """Mark every non-canonical member of each sha256 group as `duplicate`.

    Args:
        conn: Open database connection.
        is_excluded: Predicate identifying copies excluded by media/junk filters.

    Returns:
        Number of rows set to `duplicate` by this call.
    """
    groups: dict[str, list[db.FileRecord]] = {}
    for record in db.iter_all(conn):
        if record.sha256 is None or record.status == FileStatus.SUPPRESSED.value:
            continue
        groups.setdefault(record.sha256, []).append(record)

    marked = 0
    for records in groups.values():
        if len(records) < 2:
            continue
        canonical = _pick_canonical(
            [record for record in records if record.status == FileStatus.APPLIED.value] or records,
            is_excluded,
        )
        if canonical.status == FileStatus.DUPLICATE.value:
            db.update_fields(conn, canonical.id, status=FileStatus.SCANNED.value)
        for record in records:
            if record.id == canonical.id or record.status == FileStatus.APPLIED.value:
                continue
            db.update_fields(conn, record.id, status=FileStatus.DUPLICATE.value)
            marked += 1
    return marked


def _tree_files(folder: Path) -> list[Path] | None:
    """List content files of a directory tree, or None if unsafe to compare."""
    if folder.is_symlink() or not folder.is_dir():
        return None
    files = []
    for path in folder.rglob("*"):
        if path.is_symlink():
            return None
        if path.is_file() and path.name not in _IGNORED_TREE_NAMES:
            files.append(path)
    return files


def _tree_fingerprint(folder: Path, files: list[Path]) -> frozenset[tuple[str, str]]:
    """Fingerprint a directory tree by relative paths and SHA-256 file contents."""
    return frozenset((path.relative_to(folder).as_posix(), common.sha256_file(path)) for path in files)


def mark_duplicate_folders(conn: sqlite3.Connection, vault_root: Path) -> int:
    """Mark planned directory rows whose tree already exists in the vault as `duplicate`.

    Args:
        conn: Open database connection.
        vault_root: Vault root that applied directory rows are relative to.

    Returns:
        Number of rows set to `duplicate` by this call.
    """
    records = list(db.iter_all(conn))
    pending = [
        record
        for record in records
        if record.status == FileStatus.PLANNED.value and not record.sha256 and Path(record.source_path).is_dir()
    ]
    if not pending:
        return 0
    applied: dict[Path, list[Path]] = {}
    for record in records:
        if (
            record.status == FileStatus.APPLIED.value
            and not record.sha256
            and record.target_rel_path
            and record.target_file_name
        ):
            folder = vault_root / record.target_rel_path / record.target_file_name
            files = _tree_files(folder)
            if files:
                applied[folder] = files
    fingerprints: dict[Path, frozenset[tuple[str, str]]] = {}
    marked = 0
    for record in pending:
        source = Path(record.source_path)
        files = _tree_files(source)
        if not files:
            continue
        candidates = [folder for folder, members in applied.items() if len(members) == len(files)]
        if not candidates:
            continue
        fingerprint = _tree_fingerprint(source, files)
        for folder in candidates:
            if folder not in fingerprints:
                fingerprints[folder] = _tree_fingerprint(folder, applied[folder])
            if fingerprints[folder] == fingerprint:
                db.update_fields(conn, record.id, status=FileStatus.DUPLICATE.value)
                marked += 1
                break
    return marked


def find_duplicates_of(conn: sqlite3.Connection, sha256: str) -> list[db.FileRecord]:
    """List every record sharing `sha256` except the canonical one.

    Args:
        conn: Open database connection.
        sha256: Hex digest to search for.

    Returns:
        Non-canonical records sharing `sha256`.
    """
    records = db.find_by_sha256(conn, sha256)
    if len(records) < 2:
        return []
    canonical = _pick_canonical(records)
    return [record for record in records if record.id != canonical.id]
