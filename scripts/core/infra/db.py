"""SQLite persistence layer for the vault file index (`_META/vault.db`).

Every scanned file becomes one row in the `files` table. Downstream services
(`plan`, `apply`, `docs`, `status`) read and update rows through the helpers
here rather than scattering SQL across the codebase.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from scripts.core.domain.enums import FileStatus, SecurityFlag
from scripts.core.infra import fs_safe

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    ext TEXT,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT,
    md5 TEXT,
    created_at_orig TEXT,
    modified_at_orig TEXT,
    bundle_id TEXT,
    is_signed_immutable INTEGER NOT NULL DEFAULT 0,
    media_class TEXT,
    security_flag TEXT NOT NULL DEFAULT 'normal',
    target_rel_path TEXT,
    target_file_name TEXT,
    classification_source TEXT,
    confidence REAL,
    status TEXT NOT NULL DEFAULT 'scanned',
    UNIQUE(source_id, source_path)
);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_md5 ON files(md5);
CREATE INDEX IF NOT EXISTS idx_files_bundle_id ON files(bundle_id);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE TABLE IF NOT EXISTS folder_aliases (
    old_rel_path TEXT PRIMARY KEY,
    new_rel_path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppressed_content (
    sha256 TEXT PRIMARY KEY,
    origin_file_id INTEGER NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

_FIELDS = (
    "source_id",
    "source_path",
    "file_name",
    "ext",
    "size_bytes",
    "sha256",
    "md5",
    "created_at_orig",
    "modified_at_orig",
    "bundle_id",
    "is_signed_immutable",
    "media_class",
    "security_flag",
    "target_rel_path",
    "target_file_name",
    "classification_source",
    "confidence",
    "status",
)
_ALLOWED_FIELDS = frozenset(_FIELDS)


@dataclass
class FileRecord:
    """One row of the `files` table."""

    source_id: str
    source_path: str
    file_name: str
    ext: str | None
    size_bytes: int
    sha256: str | None = None
    md5: str | None = None
    created_at_orig: str | None = None
    modified_at_orig: str | None = None
    bundle_id: str | None = None
    is_signed_immutable: bool = False
    media_class: str | None = None
    security_flag: str = SecurityFlag.NORMAL.value
    target_rel_path: str | None = None
    target_file_name: str | None = None
    classification_source: str | None = None
    confidence: float | None = None
    status: str = FileStatus.SCANNED.value
    id: int | None = None


def connect(db_path: Path) -> sqlite3.Connection:
    """Open a connection to the vault database, creating the schema if needed.

    Args:
        db_path: Path to the SQLite database file.

    Returns:
        A connection with `row_factory` set to `sqlite3.Row` and the schema
        already applied.

    Raises:
        OSError: If a parent directory or existing database path is unsafe or a symlink.
    """
    fs_safe.ensure_directory_no_symlink(db_path.parent)
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"), Path(f"{db_path}-journal")):
        with suppress(FileNotFoundError):
            fs_safe.stat_regular_file_no_symlink(candidate)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside a `BEGIN IMMEDIATE` SQLite transaction.

    Commits cleanly when the block exits normally and rolls back on any
    exception (preserving the original error even if rollback fails).

    Args:
        conn: Open SQLite connection.

    Yields:
        The same connection inside the active write transaction.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except BaseException:
        with suppress(sqlite3.Error):
            conn.rollback()
        raise


def _rebase(rel_path: str, old: str, new: str) -> str | None:
    """Return `rel_path` moved from under `old` to `new`, or None if unrelated."""
    if rel_path == old:
        return new
    if rel_path.startswith(old + "/"):
        return new + rel_path[len(old) :]
    return None


def record_folder_rename(conn: sqlite3.Connection, old_rel_path: str, new_rel_path: str) -> None:
    """Remember a vault folder rename so later planning follows it.

    Existing aliases that pointed into the renamed folder are rewritten, so a
    chain of renames always resolves in one step. The caller owns the transaction.

    Args:
        conn: Open vault database connection.
        old_rel_path: Previous folder path relative to the vault root.
        new_rel_path: New folder path relative to the vault root.
    """
    if old_rel_path == new_rel_path:
        return
    for row in conn.execute("SELECT old_rel_path, new_rel_path FROM folder_aliases").fetchall():
        rebased = _rebase(row["new_rel_path"], old_rel_path, new_rel_path)
        if rebased is not None:
            conn.execute(
                "UPDATE folder_aliases SET new_rel_path = ? WHERE old_rel_path = ?", (rebased, row["old_rel_path"])
            )
    conn.execute("DELETE FROM folder_aliases WHERE old_rel_path = ?", (new_rel_path,))
    conn.execute(
        "INSERT OR REPLACE INTO folder_aliases (old_rel_path, new_rel_path) VALUES (?, ?)",
        (old_rel_path, new_rel_path),
    )


def load_folder_aliases(conn: sqlite3.Connection) -> dict[str, str]:
    """Return recorded folder renames as old path -> current path.

    Args:
        conn: Open database connection.

    Returns:
        Mapping of historical folder paths to their current locations.
    """
    return {row["old_rel_path"]: row["new_rel_path"] for row in conn.execute("SELECT * FROM folder_aliases")}


def resolve_folder_alias(aliases: dict[str, str], rel_path: str | None) -> str | None:
    """Map a planned folder through the most specific recorded rename.

    Args:
        aliases: Mapping from `load_folder_aliases`.
        rel_path: Planned folder relative to the vault root, or None.

    Returns:
        The current folder path, or `rel_path` when no rename applies.
    """
    if rel_path is None:
        return None
    for old in sorted(aliases, key=len, reverse=True):
        rebased = _rebase(rel_path, old, aliases[old])
        if rebased is not None:
            return rebased
    return rel_path


def init_db(db_path: Path) -> None:
    """Create the vault database and schema if they do not already exist.

    Args:
        db_path: Path to the SQLite database file.
    """
    connect(db_path).close()


def _row_to_record(row: sqlite3.Row) -> FileRecord:
    """Convert a raw SQLite row into a `FileRecord`.

    Args:
        row: Row fetched from the `files` table.

    Returns:
        The corresponding `FileRecord`.
    """
    data = dict(row)
    data["is_signed_immutable"] = bool(data["is_signed_immutable"])
    return FileRecord(**data)


def upsert_file_record(conn: sqlite3.Connection, record: FileRecord) -> int:
    """Insert or update a file record, keyed on `(source_id, source_path)`.

    Args:
        conn: Open database connection.
        record: Record to persist. `record.id` is ignored on input.

    Returns:
        The row id of the inserted or updated record.
    """
    columns = ", ".join(_FIELDS)
    placeholders = ", ".join(f":{f}" for f in _FIELDS)
    updates = ", ".join(f"{f} = excluded.{f}" for f in _FIELDS if f not in ("source_id", "source_path"))
    sql = (
        f"INSERT INTO files ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(source_id, source_path) DO UPDATE SET {updates} "
        f"WHERE files.status != '{FileStatus.APPLIED.value}'"
    )
    params = {field: getattr(record, field) for field in _FIELDS}
    params["is_signed_immutable"] = int(record.is_signed_immutable)
    conn.execute(sql, params)
    conn.commit()
    row = conn.execute(
        "SELECT id FROM files WHERE source_id = ? AND source_path = ?",
        (record.source_id, record.source_path),
    ).fetchone()
    return row["id"]


def get_by_id(conn: sqlite3.Connection, file_id: int) -> FileRecord | None:
    """Fetch a single record by its row id.

    Args:
        conn: Open database connection.
        file_id: Row id to look up.

    Returns:
        The matching `FileRecord`, or None if not found.
    """
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    return _row_to_record(row) if row else None


def find_by_sha256(conn: sqlite3.Connection, sha256: str) -> list[FileRecord]:
    """Find all records with a given SHA-256 digest.

    Args:
        conn: Open database connection.
        sha256: Hex digest to search for.

    Returns:
        Matching records, ordered by id.
    """
    rows = conn.execute("SELECT * FROM files WHERE sha256 = ? ORDER BY id", (sha256,)).fetchall()
    return [_row_to_record(row) for row in rows]


def find_by_md5(conn: sqlite3.Connection, md5: str) -> list[FileRecord]:
    """Find all records with a given MD5 digest.

    Args:
        conn: Open database connection.
        md5: Hex digest to search for.

    Returns:
        Matching records, ordered by id.
    """
    rows = conn.execute("SELECT * FROM files WHERE md5 = ? ORDER BY id", (md5,)).fetchall()
    return [_row_to_record(row) for row in rows]


def find_by_filename(conn: sqlite3.Connection, file_name: str) -> list[FileRecord]:
    """Find all records with a given file name.

    Args:
        conn: Open database connection.
        file_name: Base file name to search for (exact match).

    Returns:
        Matching records, ordered by id.
    """
    rows = conn.execute("SELECT * FROM files WHERE file_name = ? ORDER BY id", (file_name,)).fetchall()
    return [_row_to_record(row) for row in rows]


def iter_all(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    source_id: str | None = None,
) -> Iterator[FileRecord]:
    """Iterate over file records, optionally filtered.

    Args:
        conn: Open database connection.
        status: If given, only yield records with this `status`.
        source_id: If given, only yield records with this `source_id`.

    Yields:
        Matching `FileRecord` instances, ordered by id.
    """
    clauses = []
    params: list[str] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if source_id is not None:
        clauses.append("source_id = ?")
        params.append(source_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    cursor = conn.execute(f"SELECT * FROM files{where} ORDER BY id", params)
    for row in cursor:
        yield _row_to_record(row)


def update_fields(conn: sqlite3.Connection, file_id: int, **fields: object) -> None:
    """Update whitelisted columns on a single record.

    Args:
        conn: Open database connection.
        file_id: Row id to update.
        **fields: Column/value pairs to set. Keys must belong to `_ALLOWED_FIELDS`.

    Raises:
        ValueError: If an unknown column name is supplied.
    """
    if not fields:
        return
    unknown = set(fields) - _ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"Unknown file record column(s): {', '.join(sorted(unknown))}")
    assignments = ", ".join(f"{key} = ?" for key in fields)
    owns_transaction = not conn.in_transaction
    conn.execute(f"UPDATE files SET {assignments} WHERE id = ?", (*fields.values(), file_id))
    if owns_transaction:
        conn.commit()


def count_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    """Count records grouped by lifecycle status.

    Args:
        conn: Open database connection.

    Returns:
        Mapping of `status` to row count.
    """
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM files GROUP BY status").fetchall()
    return {row["status"]: row["n"] for row in rows}


def has_suppressed_content(conn: sqlite3.Connection) -> bool:
    """Return True when at least one content tombstone exists.

    Args:
        conn: Open database connection.

    Returns:
        Whether `suppressed_content` is non-empty.
    """
    return conn.execute("SELECT 1 FROM suppressed_content LIMIT 1").fetchone() is not None


def suppressed_record_ids(conn: sqlite3.Connection) -> set[int]:
    """Find non-applied records blocked by content tombstones or their bundles.

    Args:
        conn: Open database connection.

    Returns:
        Record ids blocked from planning or applying.
    """
    rows = conn.execute(
        """
        SELECT id FROM files
        WHERE status != 'applied' AND (
            sha256 IN (SELECT sha256 FROM suppressed_content)
            OR bundle_id IN (
                SELECT bundle_id FROM files
                WHERE bundle_id IS NOT NULL AND sha256 IN (SELECT sha256 FROM suppressed_content)
            )
        )
        """
    )
    return {row["id"] for row in rows}


def record_deleted_copy(conn: sqlite3.Connection, file_id: int, sha256: str) -> None:
    """Tombstone the content of a deleted applied copy so it is never re-imported.

    The caller owns the transaction.

    Args:
        conn: Open database connection.
        file_id: Primary key of the deleted applied copy.
        sha256: Content SHA-256 digest to suppress.
    """
    conn.execute(
        "INSERT OR IGNORE INTO suppressed_content (sha256, origin_file_id) VALUES (?, ?)",
        (sha256, file_id),
    )
    conn.execute("UPDATE files SET status = 'suppressed' WHERE id = ? AND status = 'applied'", (file_id,))


def suppress_deleted_content(conn: sqlite3.Connection) -> int:
    """Stand down pending records matching tombstones and their bundle partners.

    The caller owns the transaction.

    Args:
        conn: Open database connection.

    Returns:
        Number of rows changed to `suppressed`.
    """
    ids = suppressed_record_ids(conn)
    if not ids:
        return 0
    before = conn.total_changes
    conn.executemany(
        "UPDATE files SET status = 'suppressed' WHERE id = ? AND status != 'suppressed'",
        ((file_id,) for file_id in ids),
    )
    return conn.total_changes - before


def get_source_entry_state(conn: sqlite3.Connection, source_id: str, source_path: str) -> sqlite3.Row | None:
    """Fetch existing status, hash, and size for a `(source_id, source_path)` pair.

    Args:
        conn: Open database connection.
        source_id: Logical source identifier.
        source_path: Absolute path on the source.

    Returns:
        SQLite row containing `status`, `sha256`, and `size_bytes`, or None.
    """
    return conn.execute(
        "SELECT status, sha256, size_bytes FROM files WHERE source_id = ? AND source_path = ?",
        (source_id, source_path),
    ).fetchone()


def get_source_bundle_state(conn: sqlite3.Connection, source_id: str, source_path: str) -> sqlite3.Row | None:
    """Fetch existing status and `bundle_id` for a `(source_id, source_path)` pair.

    Args:
        conn: Open database connection.
        source_id: Logical source identifier.
        source_path: Absolute path on the source.

    Returns:
        SQLite row containing `status` and `bundle_id`, or None.
    """
    return conn.execute(
        "SELECT status, bundle_id FROM files WHERE source_id = ? AND source_path = ?",
        (source_id, source_path),
    ).fetchone()


def get_applied_dates_by_path(
    conn: sqlite3.Connection, target_rel_path: str, target_file_name: str
) -> sqlite3.Row | None:
    """Fetch `id`, `created_at_orig`, and `modified_at_orig` for an applied vault path.

    Args:
        conn: Open database connection.
        target_rel_path: Folder relative to the vault root.
        target_file_name: File name inside that folder.

    Returns:
        SQLite row or None when no applied record matches.
    """
    return conn.execute(
        "SELECT id, created_at_orig, modified_at_orig FROM files "
        "WHERE status = 'applied' AND target_rel_path = ? AND target_file_name = ?",
        (target_rel_path, target_file_name),
    ).fetchone()


def update_applied_destination(
    conn: sqlite3.Connection,
    file_id: int,
    target_rel_path: str,
    target_file_name: str,
    *,
    mark_manual: bool = False,
) -> int:
    """Update destination columns of an applied record inside an active transaction.

    Args:
        conn: Open database connection.
        file_id: Record primary key.
        target_rel_path: New destination directory.
        target_file_name: New file name.
        mark_manual: When True, also set `classification_source='manual'` and `confidence=1.0`.

    Returns:
        Number of updated rows (expected 1).
    """
    if mark_manual:
        cursor = conn.execute(
            "UPDATE files SET target_rel_path = ?, target_file_name = ?, "
            "classification_source = 'manual', confidence = 1.0 "
            "WHERE id = ? AND status = 'applied'",
            (target_rel_path, target_file_name, file_id),
        )
    else:
        cursor = conn.execute(
            "UPDATE files SET target_rel_path = ?, target_file_name = ? WHERE id = ? AND status = 'applied'",
            (target_rel_path, target_file_name, file_id),
        )
    return cursor.rowcount


def update_applied_destination_if_matches(
    conn: sqlite3.Connection,
    file_id: int,
    new_folder: str,
    new_name: str,
    old_folder: str,
    old_name: str,
) -> int:
    """Atomically move an applied record only when its prior location still matches.

    Args:
        conn: Open database connection.
        file_id: Record primary key.
        new_folder: Destination vault-relative folder.
        new_name: Destination file or directory name.
        old_folder: Expected current folder.
        old_name: Expected current name.

    Returns:
        Number of updated rows (expected 1).
    """
    cursor = conn.execute(
        "UPDATE files SET target_rel_path = ?, target_file_name = ?, "
        "classification_source = 'manual', confidence = 1.0 "
        "WHERE id = ? AND status = 'applied' AND target_rel_path = ? AND target_file_name = ?",
        (new_folder, new_name, file_id, old_folder, old_name),
    )
    return cursor.rowcount


def update_applied_folder_if_matches(
    conn: sqlite3.Connection, file_id: int, new_folder: str, old_folder: str
) -> int:
    """Atomically update `target_rel_path` of an applied record inside a folder rename.

    Args:
        conn: Open database connection.
        file_id: Record primary key.
        new_folder: New vault-relative folder.
        old_folder: Expected current folder.

    Returns:
        Number of updated rows (expected 1).
    """
    cursor = conn.execute(
        "UPDATE files SET target_rel_path = ?, classification_source = 'manual', confidence = 1.0 "
        "WHERE id = ? AND status = 'applied' AND target_rel_path = ?",
        (new_folder, file_id, old_folder),
    )
    return cursor.rowcount


def update_duplicate_bundle_target(conn: sqlite3.Connection, bundle_id: str, target_rel_path: str) -> None:
    """Follow a moved primary bundle member for duplicate siblings with no file name.

    Args:
        conn: Open database connection.
        bundle_id: Shared bundle identifier.
        target_rel_path: New destination directory.
    """
    conn.execute(
        "UPDATE files SET target_rel_path = ? "
        "WHERE bundle_id = ? AND status = 'duplicate' AND target_file_name IS NULL",
        (target_rel_path, bundle_id),
    )


def mark_applied_signed_immutable(conn: sqlite3.Connection, file_id: int) -> int:
    """Set `is_signed_immutable = 1` for an applied record not yet flagged.

    Args:
        conn: Open database connection.
        file_id: Record primary key.

    Returns:
        Number of updated rows (expected 1).
    """
    cursor = conn.execute(
        "UPDATE files SET is_signed_immutable = 1 WHERE id = ? AND status = 'applied' AND is_signed_immutable = 0",
        (file_id,),
    )
    return cursor.rowcount


def mark_recovered_applied(conn: sqlite3.Connection, updates: list[tuple[str, str, int]]) -> None:
    """Mark verified planned rows as `applied` inside an active transaction.

    Args:
        conn: Open database connection.
        updates: Tuples of `(target_rel_path, target_file_name, record_id)`.
    """
    conn.executemany(
        "UPDATE files SET target_rel_path = ?, target_file_name = ?, status = 'applied' "
        "WHERE id = ? AND status = 'planned'",
        updates,
    )


def load_tombstone_paths(conn: sqlite3.Connection) -> dict[str, str]:
    """Map tombstoned SHA-256 digests to the vault path their deleted copy last had.

    Args:
        conn: Open database connection.

    Returns:
        Mapping of SHA-256 hex digest to last known vault-relative path (or empty string).
    """
    rows = conn.execute(
        """
        SELECT s.sha256, f.target_rel_path, f.target_file_name
        FROM suppressed_content s LEFT JOIN files f ON f.id = s.origin_file_id
        """
    ).fetchall()
    return {row[0]: f"{row[1]}/{row[2]}" if row[1] and row[2] else "" for row in rows}


def list_protected_destinations(
    db_path: Path, security_flags: list[str]
) -> list[tuple[str | None, str | None, str]]:
    """Read protected destinations from an existing database in read-only mode.

    Args:
        db_path: Path to `_META/vault.db`; never created if missing.
        security_flags: Non-empty security flag values to include.

    Returns:
        Tuples of `(target_rel_path, target_file_name, status)`.
    """
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
        placeholders = ", ".join("?" for _ in security_flags)
        return conn.execute(
            "SELECT target_rel_path, target_file_name, status FROM files "
            f"WHERE security_flag IN ({placeholders})",
            tuple(security_flags),
        ).fetchall()
