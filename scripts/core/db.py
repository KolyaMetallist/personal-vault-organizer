"""SQLite persistence layer for the vault file index (`_META/vault.db`).

Every scanned file becomes one row in the `files` table. Downstream commands
(`plan`, `apply`, `docs`, `status`) only ever read or update rows here; they
never re-walk the filesystem.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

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


@dataclass
class FileRecord:
    """One row of the `files` table.

    Attributes:
        source_id: Logical source the file came from (e.g. `work_mac`,
            `personal_mac`, `family_member_laptop`, `ext_250gb`,
            `gdrive_legacy`, `inbox`).
        source_path: Absolute path on the source machine at scan time.
        file_name: Base file name including extension.
        ext: Lowercased extension without the leading dot, or None.
        size_bytes: File size in bytes.
        sha256: Hex digest computed on scan.
        md5: Hex digest computed on scan (matches Google Drive's md5Checksum).
        created_at_orig: ISO 8601 string derived from `st_birthtime`.
        modified_at_orig: ISO 8601 string derived from `st_mtime`.
        bundle_id: Shared identifier linking File Bundling members, or None.
        is_signed_immutable: True for cryptographically signed bundles
            (`.asice`, `.p7s` + base file) whose name must never change.
        media_class: One of `document`, `diagram_or_repair_photo`,
            `regular_media`, `system_junk`.
        security_flag: One of `normal`, `never_send_to_llm`,
            `never_sync_to_onedrive`.
        target_rel_path: Proposed destination directory, relative to the
            vault root.
        target_file_name: Proposed destination file name.
        classification_source: Where the target came from, e.g. `rule`,
            `needs_llm`, `dial_api`, `default_quarantine`.
        confidence: Classifier confidence in [0.0, 1.0], or None.
        status: Lifecycle state, e.g. `scanned`, `duplicate`, `planned`,
            `applied`, `skipped`.
        id: Primary key, None for records not yet persisted.
    """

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
    security_flag: str = "normal"
    target_rel_path: str | None = None
    target_file_name: str | None = None
    classification_source: str | None = None
    confidence: float | None = None
    status: str = "scanned"
    id: int | None = None


def connect(db_path: Path) -> sqlite3.Connection:
    """Open a connection to the vault database, creating the schema if needed.

    Args:
        db_path: Path to the SQLite database file.

    Returns:
        A connection with `row_factory` set to `sqlite3.Row` and the schema
        already applied.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def _rebase(rel_path: str, old: str, new: str) -> str | None:
    """Return `rel_path` moved from under `old` to `new`, or None if unrelated."""
    if rel_path == old:
        return new
    if rel_path.startswith(old + "/"):
        return new + rel_path[len(old):]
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
    """Return recorded folder renames as old path -> current path."""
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
        "WHERE files.status != 'applied'"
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
    """Update arbitrary columns on a single record.

    Args:
        conn: Open database connection.
        file_id: Row id to update.
        **fields: Column/value pairs to set. Keys must be valid column names.
    """
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(f"UPDATE files SET {assignments} WHERE id = ?", (*fields.values(), file_id))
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


def suppressed_record_ids(conn: sqlite3.Connection) -> set[int]:
    """Find non-applied records blocked by content tombstones or their bundles."""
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
    """
    conn.execute(
        "INSERT OR IGNORE INTO suppressed_content (sha256, origin_file_id) VALUES (?, ?)",
        (sha256, file_id),
    )
    conn.execute("UPDATE files SET status = 'suppressed' WHERE id = ? AND status = 'applied'", (file_id,))


def suppress_deleted_content(conn: sqlite3.Connection) -> int:
    """Stand down pending records matching tombstones and their bundle partners.

    The caller owns the transaction.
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
