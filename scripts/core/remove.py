"""Remove a single applied vault copy and record a content tombstone.

Dry-run by default. Refuses paths outside the vault, symlinks, directories,
files inside indexed directory units, unindexed files, source originals, and
signed or bundled members.
"""

from __future__ import annotations

import sqlite3
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scripts.core import common, db

_SKIPPED_TOP_DIRS = frozenset({"_META"})


class RemoveError(Exception):
    """A vault file cannot be safely removed."""


@dataclass(frozen=True)
class RemovePlan:
    """Verified removal target returned by `remove_file`.

    Attributes:
        record_id: Index primary key of the applied file record.
        rel_path: NFC-normalized vault-relative path.
        sha256: SHA-256 hex digest verified from disk.
        size_bytes: File size in bytes.
        suppressed_additional: Count of other pending records suppressed by the
            tombstone (always 0 on dry-run).
        executed: True if the file was deleted and tombstoned.
    """

    record_id: int
    rel_path: str
    sha256: str
    size_bytes: int
    suppressed_additional: int = 0
    executed: bool = False


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _validate_rel_path(value: str) -> PurePosixPath:
    """Validate a nonempty vault-relative POSIX path without traversal."""
    normalized = value.strip().replace("\\", "/")
    rel = PurePosixPath(normalized)
    if (
        not normalized
        or rel.is_absolute()
        or any(part in ("", ".", "..") for part in normalized.split("/"))
        or rel.parts[0] in _SKIPPED_TOP_DIRS
    ):
        raise RemoveError(f"Invalid vault-relative path: {value!r}")
    return rel


def _resolve_regular_file(root: Path, rel: PurePosixPath) -> Path:
    """Ensure every path component exists without following symlinks."""
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise RemoveError(f"Cannot access vault directory {current}: {exc}") from exc
        if not stat.S_ISDIR(mode):
            raise RemoveError(f"Vault parent is not a real directory: {current}")
    target = current / rel.parts[-1]
    try:
        mode = target.lstat().st_mode
    except OSError as exc:
        raise RemoveError(f"Cannot access vault file {target}: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise RemoveError(f"Target is not a regular file: {rel}")
    return target


def _applied_records_by_path(conn: sqlite3.Connection) -> dict[str, db.FileRecord]:
    """Map NFC vault-relative paths of applied records to their records."""
    mapping: dict[str, db.FileRecord] = {}
    for record in db.iter_all(conn, status="applied"):
        if record.target_rel_path and record.target_file_name:
            mapping[_nfc(f"{record.target_rel_path}/{record.target_file_name}")] = record
    return mapping


def remove_file(
    conn: sqlite3.Connection,
    config: dict,
    rel_path: str,
    *,
    execute: bool = False,
) -> RemovePlan:
    """Validate and optionally delete one applied copy inside the vault.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        rel_path: Vault-relative path of the applied file to remove.
        execute: When True, delete the vault copy and record a tombstone;
            otherwise perform a read-only dry-run.

    Returns:
        Details of the verified removal target and execution state.

    Raises:
        RemoveError: If the path is invalid, unsafe, unindexed, protected,
            changed on disk, or deletion fails.
    """
    root = common.get_vault_root(config)
    if not root.is_dir():
        raise RemoveError(f"Vault root is not accessible: {root}")
    rel = _validate_rel_path(rel_path)
    target = _resolve_regular_file(root, rel)
    nfc_rel = _nfc(rel.as_posix())

    records = _applied_records_by_path(conn)
    if any(_nfc(str(parent)) in records for parent in rel.parents if str(parent) != "."):
        raise RemoveError(f"File is inside an indexed directory unit: {nfc_rel}")
    record = records.get(nfc_rel)
    if record is None or record.id is None:
        raise RemoveError(f"No applied index record found for: {nfc_rel}")
    if record.is_signed_immutable or record.bundle_id:
        raise RemoveError(f"Protected signed or bundled file cannot be removed: {nfc_rel}")
    if record.source_path and target.resolve() == Path(record.source_path).resolve():
        raise RemoveError(f"Refusing to delete a file that is its own source original: {nfc_rel}")

    sha256 = common.sha256_file(target)
    size_bytes = target.stat().st_size
    if record.sha256 and sha256 != record.sha256:
        raise RemoveError(f"Content changed since indexing (SHA-256 mismatch): {nfc_rel}")

    if not execute:
        return RemovePlan(
            record_id=record.id,
            rel_path=nfc_rel,
            sha256=sha256,
            size_bytes=size_bytes,
            executed=False,
        )

    try:
        conn.execute("BEGIN IMMEDIATE")
        db.record_deleted_copy(conn, record.id, sha256)
        target.unlink()
        suppressed_additional = db.suppress_deleted_content(conn)
        conn.commit()
    except (OSError, sqlite3.Error) as exc:
        conn.rollback()
        raise RemoveError(f"Removal failed: {exc}") from exc

    return RemovePlan(
        record_id=record.id,
        rel_path=nfc_rel,
        sha256=sha256,
        size_bytes=size_bytes,
        suppressed_additional=suppressed_additional,
        executed=True,
    )
