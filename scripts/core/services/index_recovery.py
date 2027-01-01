"""Recover applied index rows from a verified, pre-replan catalog snapshot."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import nullcontext
from pathlib import Path

from scripts.core.domain.enums import FileStatus
from scripts.core.infra import common, db, fs_safe


def _tree_contents(root: Path) -> dict[Path, str | None]:
    """Return relative paths and digests for a directory with no symlinks."""
    result: dict[Path, str | None] = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"Cannot verify directory entry: {path}")
        result[path.relative_to(root)] = common.sha256_file(path) if path.is_file() else None
    return result


def recover(
    conn: sqlite3.Connection, config: common.VaultConfigInput, catalog_path: Path, mapping_path: Path, *, execute: bool
) -> int:
    """Restore planned rows to verified catalog paths without copying or moving files.

    Args:
        conn: Open database connection.
        config: Loaded configuration.
        catalog_path: Saved pre-replan HTML catalog snapshot.
        mapping_path: Private `0600` applied rename mapping JSON.
        execute: Commit updates when True; otherwise validate only.

    Returns:
        Number of verified records restored (or that would be restored).
    """
    root = common.get_vault_root(config)
    match = re.search(
        r'<script type="application/json" id="vault-data">(.*?)</script>',
        catalog_path.read_text(encoding="utf-8"),
        re.DOTALL,
    )
    if match is None:
        raise ValueError("Expected embedded data in the pre-replan vault catalog")
    try:
        fs_safe.require_private_file(mapping_path, label="applied mapping")
    except fs_safe.UnsafePathError as exc:
        raise ValueError("Expected a private, non-symlink applied mapping (0600)") from exc
    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    if mapping.get("applied") is not True:
        raise ValueError("Expected an applied rename mapping")
    overrides = {entry["record_id"]: entry for entry in mapping["entries"]}
    if len(overrides) != len(mapping["entries"]):
        raise ValueError("Duplicate record IDs in applied mapping")

    nodes = [json.loads(match.group(1))]
    catalog_paths: set[Path] = set()
    while nodes:
        node = nodes.pop()
        nodes.extend(node["dirs"])
        for entry in node["files"]:
            relative = Path(node["path"]) / entry["name"]
            if relative in catalog_paths:
                raise ValueError(f"Duplicate catalog destination: {relative}")
            catalog_paths.add(relative)

    ctx = db.transaction(conn) if execute else nullcontext(conn)
    with ctx:
        updates: list[tuple[str, str, int]] = []
        verified: set[Path] = set()
        for record in db.iter_all(conn):
            entry = overrides.pop(record.id, None)
            if record.status not in (FileStatus.PLANNED.value, FileStatus.APPLIED.value):
                if entry is not None:
                    raise ValueError(f"Mapped record is not recoverable: {record.id}")
                continue
            if not record.target_rel_path or not record.target_file_name or record.id is None:
                raise ValueError("Missing indexed destination or record ID")
            relative = Path(record.target_rel_path) / record.target_file_name
            if entry is not None:
                if record.sha256 != entry["sha256"]:
                    raise ValueError(f"Mapping digest disagrees with index for record {record.id}")
                relative = Path(entry["applied_path"])
            if relative not in catalog_paths and entry is None and record.status == FileStatus.PLANNED.value:
                continue
            if (
                relative not in catalog_paths
                or relative in verified
                or relative.is_absolute()
                or ".." in relative.parts
            ):
                raise ValueError(f"Missing, unsafe or ambiguous catalog destination: {relative}")
            destination = root / relative
            if destination.resolve() != destination or not destination.is_relative_to(root):
                raise ValueError(f"Unsafe catalog destination: {relative}")
            if record.sha256:
                valid = destination.is_file() and common.sha256_file(destination) == record.sha256
            else:
                source = Path(record.source_path)
                valid = (
                    source.is_dir()
                    and not source.is_symlink()
                    and destination.is_dir()
                    and _tree_contents(source) == _tree_contents(destination)
                )
            if not valid:
                raise ValueError(f"Cannot verify existing vault copy for record {record.id}: {relative}")
            verified.add(relative)
            if record.status == FileStatus.PLANNED.value:
                updates.append((str(relative.parent), relative.name, record.id))
            elif destination != root / record.target_rel_path / record.target_file_name:
                raise ValueError(f"Mapping disagrees with an already-applied record: {record.id}")
        if overrides or verified != catalog_paths:
            raise ValueError(
                f"Unmatched evidence: {len(overrides)} mapping entries, "
                f"{len(catalog_paths - verified)} catalog paths"
            )
        if execute:
            db.mark_recovered_applied(conn, updates)
    return len(updates)
