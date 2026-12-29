"""Read-only check of whether a source's files are safely held by the vault.

Answers the question asked before deleting originals on a source machine: is
every file under the configured roots of one source present in the vault by
content, deliberately removed from it, or mere system junk? Nothing is moved,
deleted or re-indexed; the only write is a new private JSON report.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from scripts.core import common, db, plan, scan

IN_VAULT = "in_vault"
REMOVED_FROM_VAULT = "removed_from_vault"
JUNK = "junk"
NOT_IN_VAULT = "not_in_vault"
CATEGORIES = (IN_VAULT, REMOVED_FROM_VAULT, JUNK, NOT_IN_VAULT)

_VAULT_SKIPPED_TOP_DIRS = frozenset({"_META"})


class SourceCoverageError(Exception):
    """The coverage check cannot run or its report cannot be written."""


@dataclass
class FolderSummary:
    """Per-folder counts and whether the folder's originals are all accounted for.

    Attributes:
        folder: Folder path relative to the common parent of the source roots.
        counts: Number of files per category.
    """

    folder: str
    counts: Counter = field(default_factory=Counter)

    @property
    def deletable(self) -> bool:
        """True if no file in this folder is missing from the vault."""
        return self.counts[NOT_IN_VAULT] == 0


@dataclass
class CoverageResult:
    """Outcome of one coverage check.

    Attributes:
        entries: One dict per source file, in walk order.
        folders: Per-folder summaries, sorted by folder.
        errors: Unreadable folders or files; such a check is not conclusive.
        report_path: Private JSON report written for this run.
    """

    entries: list[dict]
    folders: list[FolderSummary]
    errors: list[str]
    report_path: Path

    @property
    def counts(self) -> Counter:
        """Number of source files per category."""
        return Counter(entry["category"] for entry in self.entries)


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _iter_source_files(root: Path, recursive: bool, errors: list[str]) -> Iterator[Path]:
    """Yield every regular file under one configured source root, links excluded."""

    def on_error(exc: OSError) -> None:
        errors.append(f"{exc.filename}: {exc.strerror}")

    if not recursive:
        try:
            with os.scandir(root) as entries:
                yield from sorted(
                    (Path(entry.path) for entry in entries if entry.is_file(follow_symlinks=False)),
                    key=lambda path: path.name,
                )
        except OSError as exc:
            on_error(exc)
        return
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if not path.is_symlink() and path.is_file():
                yield path


def _vault_hashes(vault_root: Path) -> dict[str, str]:
    """Map the SHA-256 of every regular file in the vault to one vault-relative path."""
    hashes: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(vault_root):
        base = Path(dirpath)
        if base == vault_root:
            dirnames[:] = [name for name in dirnames if name not in _VAULT_SKIPPED_TOP_DIRS]
        dirnames.sort()
        for name in sorted(filenames):
            path = base / name
            if path.is_symlink() or not path.is_file():
                continue
            hashes.setdefault(common.sha256_file(path), _nfc(path.relative_to(vault_root).as_posix()))
    return hashes


def _tombstones(conn: sqlite3.Connection) -> dict[str, str]:
    """Map tombstoned content to the vault path its deleted copy last had."""
    rows = conn.execute(
        """
        SELECT s.sha256, f.target_rel_path, f.target_file_name
        FROM suppressed_content s LEFT JOIN files f ON f.id = s.origin_file_id
        """
    ).fetchall()
    return {
        row[0]: f"{row[1]}/{row[2]}" if row[1] and row[2] else ""
        for row in rows
    }


def _source_sha256(path: Path, record: db.FileRecord | None, rehash: bool) -> str:
    """Reuse the indexed hash while size and mtime are unchanged; hash otherwise."""
    if not rehash and record is not None and record.sha256:
        if path.stat().st_size == record.size_bytes and common.get_orig_dates(path)[1] == record.modified_at_orig:
            return record.sha256
    return common.sha256_file(path)


def _write_new_private(path: Path, payload: dict) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        common.ensure_parent_dir(path)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise SourceCoverageError(f"Cannot create private report {path}: {exc}") from exc


def check_source(
    conn: sqlite3.Connection,
    config: dict,
    source_id: str,
    report_path: Path,
    *,
    rehash: bool = False,
) -> CoverageResult:
    """Classify every file under one source's enabled roots against the vault.

    Args:
        conn: Open index connection.
        config: Loaded configuration with `sources` and the vault root.
        source_id: Source whose enabled entries define the roots to check.
        report_path: New private JSON report; must not exist yet.
        rehash: Hash every source file instead of reusing unchanged index hashes.

    Returns:
        Per-file entries, per-folder summaries and any read errors.

    Raises:
        SourceCoverageError: If no enabled root exists for the source, the
            report already exists, or it cannot be written.
    """
    roots = [(root, recursive) for _, root, recursive in scan.configured_sources(config, source_id)]
    if not roots:
        raise SourceCoverageError(f"No enabled sources configured for {source_id!r}")
    if report_path.exists():
        raise SourceCoverageError(f"Report already exists: {report_path}")
    missing = [str(root) for root, _ in roots if not root.is_dir()]
    if missing:
        raise SourceCoverageError(f"Source root is not available: {', '.join(missing)}")

    media_filter = common.load_media_filter(config=config)
    records = {_nfc(record.source_path): record for record in db.iter_all(conn, source_id=source_id)}
    vault_hashes = _vault_hashes(common.get_vault_root(config))
    tombstones = _tombstones(conn)
    common_parent = Path(os.path.commonpath([str(root) for root, _ in roots]))
    if len(roots) == 1 and roots[0][1]:
        common_parent = roots[0][0].parent

    errors: list[str] = []
    entries: list[dict] = []
    folders: dict[str, FolderSummary] = {}
    seen: set[str] = set()
    for root, recursive in roots:
        for path in _iter_source_files(root, recursive, errors):
            key = _nfc(str(path))
            if key in seen:
                continue
            seen.add(key)
            record = records.get(key)
            try:
                sha256 = _source_sha256(path, record, rehash)
                size = path.stat().st_size
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            entry: dict = {
                "source_path": key,
                "size": size,
                "sha256": sha256,
                "index_status": record.status if record else None,
            }
            if sha256 in vault_hashes:
                entry.update(category=IN_VAULT, vault_path=vault_hashes[sha256])
            elif sha256 in tombstones:
                entry.update(category=REMOVED_FROM_VAULT, removed_vault_path=tombstones[sha256])
            elif plan.is_system_junk(path.name, key, media_filter):
                entry["category"] = JUNK
            else:
                entry["category"] = NOT_IN_VAULT
            entries.append(entry)
            folder = _nfc(path.parent.relative_to(common_parent).as_posix())
            folders.setdefault(folder, FolderSummary(folder)).counts[entry["category"]] += 1

    summaries = [folders[name] for name in sorted(folders)]
    payload = {
        "source_id": source_id,
        "roots": [{"path": str(root), "recursive": recursive} for root, recursive in roots],
        "counts": dict(Counter(entry["category"] for entry in entries)),
        "errors": errors,
        "folders": [
            {"folder": summary.folder, "deletable": summary.deletable, "counts": dict(summary.counts)}
            for summary in summaries
        ],
        "entries": entries,
    }
    _write_new_private(report_path, payload)
    return CoverageResult(entries=entries, folders=summaries, errors=errors, report_path=report_path)
