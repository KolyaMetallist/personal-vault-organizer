"""Reconcile confirmed missing vault copies without deleting any files."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from pathlib import Path

from scripts.core import common, db


class ReconcileError(Exception):
    """A missing-file review cannot be safely created or applied."""


def _relative_path(value: str) -> Path:
    """Validate a nonempty vault-relative path without traversal."""
    path = Path(value)
    if not value or path.is_absolute() or any(part in (".", "..") for part in value.split("/")):
        raise ReconcileError(f"Invalid vault-relative path: {value!r}")
    return path


def _check_directory(root: Path, relative: Path) -> Path:
    """Require every directory component to exist without following symlinks."""
    current = root
    for part in relative.parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise ReconcileError(f"Cannot access vault directory {current}: {exc}") from exc
        if not stat.S_ISDIR(mode):
            raise ReconcileError(f"Vault directory is not a real directory: {current}")
    return current


def _destination(root: Path, record: db.FileRecord) -> tuple[Path, str]:
    """Return a validated destination and its relative path for an indexed file."""
    if not record.target_rel_path or not record.target_file_name:
        raise ReconcileError(f"Applied record {record.id} has no destination")
    folder = _relative_path(record.target_rel_path)
    name = _relative_path(record.target_file_name)
    if len(name.parts) != 1:
        raise ReconcileError(f"Applied record {record.id} has an invalid filename")
    parent = _check_directory(root, folder)
    relative = str(folder / name)
    return parent / name, relative


def _is_missing(path: Path) -> bool:
    """Check a single destination without treating access errors as deletion."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise ReconcileError(f"Cannot inspect {path}: {exc}") from exc
    return False


def _review_entries(conn: sqlite3.Connection, root: Path, folder: str) -> list[dict]:
    """Find missing applied copies in one folder and validate bundle completeness."""
    relative_folder = _relative_path(folder)
    _check_directory(root, relative_folder)
    records = list(db.iter_all(conn))
    missing: list[dict] = []
    selected_ids: set[int] = set()
    for record in records:
        if record.status != "applied" or not record.target_rel_path:
            continue
        rel_dir = _relative_path(record.target_rel_path)
        if rel_dir != relative_folder and relative_folder not in rel_dir.parents:
            continue
        path, relative = _destination(root, record)
        if not _is_missing(path):
            continue
        if not record.sha256 or not re.fullmatch(r"[0-9a-f]{64}", record.sha256):
            raise ReconcileError(f"Missing copy has no usable SHA-256; manual review required: {relative}")
        missing.append({"id": record.id, "sha256": record.sha256, "vault_path": relative})
        selected_ids.add(record.id)

    bundles = {record.bundle_id for record in records if record.id in selected_ids and record.bundle_id}
    for record in records:
        if record.status == "applied" and record.bundle_id in bundles and record.id not in selected_ids:
            raise ReconcileError(
                f"Bundle {record.bundle_id} has an applied member outside the missing selection; "
                "review the complete bundle before reconciling."
            )
    return missing


def create_review(conn: sqlite3.Connection, config: dict, folder: str, report: Path) -> list[dict]:
    """Create a private, non-overwriting report of missing indexed copies.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        folder: Existing vault-relative folder to inspect recursively.
        report: New private report path.

    Returns:
        Missing indexed records included in the report.

    Raises:
        ReconcileError: If the review cannot be safely prepared.
    """
    root = common.get_vault_root(config)
    if not root.is_dir():
        raise ReconcileError(f"Vault root is not accessible: {root}")
    entries = _review_entries(conn, root, folder)
    payload = {"version": 1, "vault_root": str(root), "folder": folder, "entries": entries}
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(report, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise ReconcileError(f"Cannot create private review report {report}: {exc}") from exc
    return entries


def apply_review(conn: sqlite3.Connection, config: dict, report: Path) -> tuple[int, int]:
    """Apply an unchanged review atomically, recording content tombstones.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        report: Reviewed report created by `create_review`.

    Returns:
        Counts of missing copies and additionally suppressed pending records.

    Raises:
        ReconcileError: If the report, index, or filesystem has changed.
    """
    try:
        payload = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReconcileError(f"Cannot read review report: {exc}") from exc
    root = common.get_vault_root(config)
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or payload.get("vault_root") != str(root)
        or not isinstance(payload.get("folder"), str)
        or not isinstance(payload.get("entries"), list)
        or not root.is_dir()
    ):
        raise ReconcileError("Invalid review report or inaccessible vault root")

    try:
        conn.execute("BEGIN IMMEDIATE")
        current = _review_entries(conn, root, payload["folder"])
        if current != payload["entries"]:
            raise ReconcileError("Missing files or index changed since review; create a new report")
        for item in current:
            conn.execute(
                "INSERT OR IGNORE INTO suppressed_content (sha256, origin_file_id) VALUES (?, ?)",
                (item["sha256"], item["id"]),
            )
            conn.execute("UPDATE files SET status = 'suppressed' WHERE id = ? AND status = 'applied'", (item["id"],))
        additional = db.suppress_deleted_content(conn)
        conn.commit()
    except (sqlite3.Error, ReconcileError):
        conn.rollback()
        raise
    return len(current), additional
