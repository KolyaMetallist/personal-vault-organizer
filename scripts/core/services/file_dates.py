"""Set the date of one indexed vault copy, keeping the file and the index in step."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.core.infra import common, db


class SetDateError(Exception):
    """Raised when the path is not an applied, indexed regular file in the vault."""


@dataclass
class SetDateResult:
    """Outcome of `set_indexed_file_date`."""

    record_id: int
    path: Path
    old_dates: tuple[str | None, str | None]
    new_dates: tuple[str, str]
    birthtime_set: bool = True


def set_indexed_file_date(
    conn: sqlite3.Connection, config: common.VaultConfigInput, rel_path: str, when: datetime, *, execute: bool
) -> SetDateResult:
    """Set creation and modification dates of one applied vault file and its index row.

    Args:
        conn: Open database connection.
        config: Loaded configuration.
        rel_path: File path relative to the vault root.
        when: New date; naive values are treated as local time.
        execute: Without it, only validate and report the change.

    Returns:
        What changed, or would change.

    Raises:
        SetDateError: If the path escapes the vault, is not a regular file, or has no applied row.
    """
    vault_root = common.get_vault_root(config).resolve()
    path = vault_root / rel_path
    if path.is_symlink() or not path.is_file() or vault_root not in path.resolve().parents:
        raise SetDateError(f"{rel_path!r} is not a regular file inside the vault")
    rel = path.resolve().relative_to(vault_root)
    row = db.get_applied_dates_by_path(conn, rel.parent.as_posix(), rel.name)
    if row is None:
        raise SetDateError(f"{rel_path!r} has no applied index record")

    result = SetDateResult(
        record_id=row[0],
        path=path,
        old_dates=(row[1], row[2]),
        new_dates=(when.isoformat(), when.isoformat()),
    )
    if not execute:
        return result
    result.birthtime_set = common.set_file_times(path, when)
    result.new_dates = common.get_orig_dates(path)
    db.update_fields(conn, row[0], created_at_orig=result.new_dates[0], modified_at_orig=result.new_dates[1])
    return result
