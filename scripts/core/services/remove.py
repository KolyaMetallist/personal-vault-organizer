"""Remove a single applied vault copy and record a content tombstone."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scripts.core.domain.enums import FileStatus
from scripts.core.domain.path_rules import indexed_vault_path
from scripts.core.infra import common, db, fs_safe

_SKIPPED_TOP_DIRS = frozenset({"_META"})


class RemoveError(Exception):
    """A vault file cannot be safely removed."""


@dataclass(frozen=True)
class RemovePlan:
    """Verified removal target returned by `remove_file`."""

    record_id: int
    rel_path: str
    sha256: str
    size_bytes: int
    suppressed_additional: int = 0
    executed: bool = False


def _validate_rel_path(value: str) -> PurePosixPath:
    """Validate a nonempty vault-relative POSIX path without traversal."""
    normalized = value.strip().replace("\\", "/")
    try:
        validated = fs_safe.validate_relative_path(
            normalized,
            label="remove path",
            reject_backslashes=False,
            reserved_top_dirs=_SKIPPED_TOP_DIRS,
        )
    except fs_safe.UnsafePathError as exc:
        raise RemoveError(f"Invalid vault-relative path: {value!r}") from exc
    return PurePosixPath(validated.as_posix())


def _applied_records_by_path(conn: sqlite3.Connection) -> dict[str, db.FileRecord]:
    """Map NFC vault-relative paths of applied records to their records."""
    mapping: dict[str, db.FileRecord] = {}
    for record in db.iter_all(conn, status=FileStatus.APPLIED.value):
        if record.target_rel_path and record.target_file_name:
            mapping[fs_safe.nfc(indexed_vault_path(record.target_rel_path, record.target_file_name))] = record
    return mapping


def remove_file(
    conn: sqlite3.Connection,
    config: common.VaultConfigInput,
    rel_path: str,
    *,
    execute: bool = False,
) -> RemovePlan:
    """Validate and optionally delete one applied copy inside the vault.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        rel_path: Vault-relative path of the applied file to remove.
        execute: When True, delete and tombstone; otherwise dry-run.

    Returns:
        Details of the verified removal target and execution state.

    Raises:
        RemoveError: If validation or deletion fails.
    """
    root = common.get_vault_root(config)
    if not root.is_dir():
        raise RemoveError(f"Vault root is not accessible: {root}")
    rel = _validate_rel_path(rel_path)
    try:
        target = fs_safe.resolve_regular_file_no_symlink(root, Path(*rel.parts))
    except fs_safe.UnsafePathError as exc:
        raise RemoveError(str(exc)) from exc
    nfc_rel = fs_safe.nfc(rel.as_posix())

    records = _applied_records_by_path(conn)
    if any(fs_safe.nfc(str(parent)) in records for parent in rel.parents if str(parent) != "."):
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
        with fs_safe.deferred_unlink([target]), db.transaction(conn):
            db.record_deleted_copy(conn, record.id, sha256)
            suppressed_additional = db.suppress_deleted_content(conn)
    except fs_safe.PendingDeletionError as exc:
        raise RemoveError(f"Index updated, but the file was not fully removed; delete it manually: {exc}") from exc
    except fs_safe.DeferredRestoreError as exc:
        raise RemoveError(
            f"Removal failed and rollback was incomplete; recover the original file(s) from the hidden path(s): {exc}"
        ) from exc
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise RemoveError(f"Removal failed; the file and index were left unchanged: {exc}") from exc

    return RemovePlan(
        record_id=record.id,
        rel_path=nfc_rel,
        sha256=sha256,
        size_bytes=size_bytes,
        suppressed_additional=suppressed_additional,
        executed=True,
    )
