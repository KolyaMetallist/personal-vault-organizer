"""Content-based duplicate detection across every scanned source.

Duplicates are identified purely by the SHA-256 computed once per file during
`scan`; nothing here reads file contents again. Within a duplicate group, the
earliest-created copy is canonical and is never modified by this module -
every other member may be marked `duplicate`, except one that has already
been copied into the vault (`status == "applied"`), which is never touched.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from scripts.core import db


def _parse_created_at(value: str | None) -> datetime:
    """Parse `created_at_orig` for canonical-selection ordering.

    Args:
        value: ISO 8601 datetime string, or None.

    Returns:
        The parsed datetime, or `datetime.max` when `value` is missing or
        unparsable, so such a row never wins the earliest-wins tie-break.
    """
    if not value:
        return datetime.max
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.max


def _pick_canonical(records: list[db.FileRecord]) -> db.FileRecord:
    """Pick the canonical record of a same-sha256 group: earliest `created_at_orig` wins.

    Args:
        records: Records sharing one sha256 value; must be non-empty.

    Returns:
        The record to keep as canonical. Ties are broken by the lowest row
        id, so the choice is stable across repeated calls.
    """
    return min(records, key=lambda record: (_parse_created_at(record.created_at_orig), record.id))


def mark_duplicates(conn: sqlite3.Connection) -> int:
    """Mark every non-canonical member of each sha256 group as `duplicate`.

    Args:
        conn: Open database connection.

    Returns:
        Number of rows set to `duplicate` by this call.
    """
    groups: dict[str, list[db.FileRecord]] = {}
    for record in db.iter_all(conn):
        if record.sha256 is None or record.status == "suppressed":
            continue
        groups.setdefault(record.sha256, []).append(record)

    marked = 0
    for records in groups.values():
        if len(records) < 2:
            continue
        canonical = _pick_canonical([record for record in records if record.status == "applied"] or records)
        for record in records:
            if record.id == canonical.id or record.status == "applied":
                continue
            db.update_fields(conn, record.id, status="duplicate")
            marked += 1
    return marked


def find_duplicates_of(conn: sqlite3.Connection, sha256: str) -> list[db.FileRecord]:
    """List every record sharing `sha256` except the one that would be canonical.

    Args:
        conn: Open database connection.
        sha256: Hex digest to search for.

    Returns:
        Matching records other than the canonical one (see `mark_duplicates`
        for the earliest-created-wins rule). Empty if fewer than two records
        share `sha256`.
    """
    records = db.find_by_sha256(conn, sha256)
    if len(records) < 2:
        return []
    canonical = _pick_canonical(records)
    return [record for record in records if record.id != canonical.id]
