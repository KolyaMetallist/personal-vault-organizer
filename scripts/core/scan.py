"""Read-only filesystem scanning: walks configured sources into the vault index.

A scan only reads the filesystem and writes rows to `_META/vault.db` via
`scripts.core.db`; it never creates, renames, or deletes anything under a
scanned source. `scripts.core.bundle` is consulted at each directory level so
signed containers and other inseparable file groups are recorded correctly
from the very first scan.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from scripts.core import bundle, common, db


@dataclass
class ScanStats:
    """Outcome counters for one `scan_source` call (or a merge of several).

    Attributes:
        source_id: Logical source these stats belong to.
        files_seen: Ordinary files and opaque bundle entries visited.
        files_new: Entries inserted for the first time.
        files_updated: Entries that already existed and were refreshed.
        bundles_detected: Distinct File Bundling groups found.
        errors: Readable descriptions of per-file problems that were skipped
            rather than raised.
    """

    source_id: str
    files_seen: int = 0
    files_new: int = 0
    files_updated: int = 0
    bundles_detected: int = 0
    errors: list[str] = field(default_factory=list)


def _ext_of(path: Path) -> str | None:
    """Extract a lowercased, dot-free extension for a `FileRecord`.

    Args:
        path: File or directory path.

    Returns:
        The lowercased extension without its leading dot, or None if `path`
        has no extension.
    """
    suffix = path.suffix.lower().lstrip(".")
    return suffix or None


def _is_within(path: Path, root: Path) -> bool:
    """Check whether `path` is `root` itself or lives somewhere under it.

    Args:
        path: Resolved (symlink-free) candidate path.
        root: Resolved scan root.

    Returns:
        True if `path` is contained in `root`.
    """
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _resolve_symlink(path: Path) -> Path | None:
    """Resolve a symlink's real target.

    Args:
        path: Symlink to resolve.

    Returns:
        The resolved target path, or None if the symlink is broken.
    """
    try:
        return path.resolve(strict=True)
    except OSError:
        return None


def _dir_size(path: Path) -> int:
    """Sum the sizes of every regular file nested under `path`.

    Symlinks are never followed, so a bundle folder's reported size can
    never be inflated by a link pointing outside itself.

    Args:
        path: Directory to measure (e.g. the root of an `.asice` bundle).

    Returns:
        Total size in bytes of every regular file found; an entry that
        cannot be stat-ed is silently skipped rather than failing the sum.
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            file_path = Path(dirpath) / name
            if file_path.is_symlink():
                continue
            try:
                total += file_path.stat().st_size
            except OSError:
                continue
    return total


def _upsert_and_count(conn: sqlite3.Connection, record: db.FileRecord, stats: ScanStats) -> None:
    """Persist `record` and attribute it to `stats.files_new` or `files_updated`.

    Args:
        conn: Open database connection.
        record: Record to upsert.
        stats: Stats object to update in place.
    """
    existing = conn.execute(
        "SELECT 1 FROM files WHERE source_id = ? AND source_path = ?",
        (record.source_id, record.source_path),
    ).fetchone()
    db.upsert_file_record(conn, record)
    if existing is None:
        stats.files_new += 1
    else:
        stats.files_updated += 1


def _record_file(
    conn: sqlite3.Connection,
    source_id: str,
    path: Path,
    info: bundle.BundleInfo | None,
    stats: ScanStats,
) -> None:
    """Hash, date-stamp, and persist one ordinary file.

    Args:
        conn: Open database connection.
        source_id: Logical source `path` belongs to.
        path: File to record.
        info: Bundle membership for `path`, if any.
        stats: Stats object to update in place; errors are appended, never raised.
    """
    try:
        size_bytes = path.stat().st_size
        sha256_hex, md5_hex = common.hash_file_both(path)
        created_at, modified_at = common.get_orig_dates(path)
    except OSError as exc:
        stats.errors.append(f"{path}: {exc}")
        return

    record = db.FileRecord(
        source_id=source_id,
        source_path=str(path),
        file_name=path.name,
        ext=_ext_of(path),
        size_bytes=size_bytes,
        sha256=sha256_hex,
        md5=md5_hex,
        created_at_orig=created_at,
        modified_at_orig=modified_at,
        bundle_id=info.bundle_id if info else None,
        is_signed_immutable=info.is_signed_immutable if info else False,
        status="scanned",
    )
    _upsert_and_count(conn, record, stats)


def _record_asice_folder(
    conn: sqlite3.Connection,
    source_id: str,
    path: Path,
    info: bundle.BundleInfo,
    stats: ScanStats,
) -> None:
    """Persist a whole `.asice` folder as one opaque, unhashed entry.

    Args:
        conn: Open database connection.
        source_id: Logical source `path` belongs to.
        path: Root directory of the signed bundle.
        info: Bundle membership for `path` (always `asice_folder`).
        stats: Stats object to update in place; errors are appended, never raised.
    """
    try:
        size_bytes = _dir_size(path)
        created_at, modified_at = common.get_orig_dates(path)
    except OSError as exc:
        stats.errors.append(f"{path}: {exc}")
        return

    record = db.FileRecord(
        source_id=source_id,
        source_path=str(path),
        file_name=path.name,
        ext=_ext_of(path),
        size_bytes=size_bytes,
        sha256=None,
        md5=None,
        created_at_orig=created_at,
        modified_at_orig=modified_at,
        bundle_id=info.bundle_id,
        is_signed_immutable=info.is_signed_immutable,
        status="scanned",
    )
    _upsert_and_count(conn, record, stats)


def _scan_dir(
    conn: sqlite3.Connection,
    source_id: str,
    dir_path: Path,
    root: Path,
    visited_symlinks: set[Path],
    stats: ScanStats,
) -> None:
    """Scan one directory's direct children, then recurse into subdirectories.

    Args:
        conn: Open database connection.
        source_id: Logical source being scanned.
        dir_path: Directory to list.
        root: Resolved root of the whole scan, for the symlink-escape guard.
        visited_symlinks: Resolved targets of symlinks already followed in
            this scan, so a symlink cycle cannot recurse forever.
        stats: Stats object to update in place; errors are appended, never raised.
    """
    try:
        children = sorted(dir_path.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        stats.errors.append(f"{dir_path}: {exc}")
        return

    bundles = bundle.detect_bundles(children)
    stats.bundles_detected += len({info.bundle_id for info in bundles.values()})

    for child in children:
        if child.is_symlink():
            target = _resolve_symlink(child)
            if target is None:
                stats.errors.append(f"{child}: broken symlink")
                continue
            if not _is_within(target, root) or target in visited_symlinks:
                continue
            visited_symlinks.add(target)

        info = bundles.get(child)

        if info is not None and info.bundle_type == "asice_folder":
            stats.files_seen += 1
            _record_asice_folder(conn, source_id, child, info, stats)
            continue

        if child.is_dir():
            _scan_dir(conn, source_id, child, root, visited_symlinks, stats)
            continue

        stats.files_seen += 1
        _record_file(conn, source_id, child, info, stats)


def scan_source(conn: sqlite3.Connection, source_id: str, source_path: Path, config: dict) -> ScanStats:
    """Recursively, read-only scan one source directory into the vault index.

    Args:
        conn: Open database connection.
        source_id: Logical source identifier (e.g. `work_mac`).
        source_path: Directory to walk.
        config: Loaded configuration; unused here but accepted for signature
            symmetry with `scan_all`/`scan_inbox`, which do need it.

    Returns:
        Aggregate stats for this source.
    """
    stats = ScanStats(source_id=source_id)
    _scan_dir(conn, source_id, source_path, source_path.resolve(), set(), stats)
    return stats


def _empty_stats(source_id: str) -> ScanStats:
    """Build a zeroed `ScanStats` for merging.

    Args:
        source_id: Logical source identifier.

    Returns:
        A `ScanStats` with every counter at zero and no errors.
    """
    return ScanStats(source_id=source_id)


def _merge_stats(results: dict[str, ScanStats], source_id: str, stat: ScanStats) -> None:
    """Fold `stat` into `results[source_id]`, summing counters and errors.

    Args:
        results: Mapping being accumulated; updated in place.
        source_id: Key `stat` belongs under.
        stat: Stats to merge in.
    """
    if source_id not in results:
        results[source_id] = stat
        return
    existing = results[source_id]
    existing.files_seen += stat.files_seen
    existing.files_new += stat.files_new
    existing.files_updated += stat.files_updated
    existing.bundles_detected += stat.bundles_detected
    existing.errors.extend(stat.errors)


def scan_all(conn: sqlite3.Connection, config: dict, only_source: str | None = None) -> dict[str, ScanStats]:
    """Scan every enabled configured source, merging stats by `source_id`.

    Args:
        conn: Open database connection.
        config: Loaded configuration; read for its `sources` list.
        only_source: If given, scan only the source(s) with this `source_id`.

    Returns:
        Mapping of `source_id` to merged `ScanStats`. A configured path that
        does not exist contributes one error entry instead of raising.
    """
    results: dict[str, ScanStats] = {}
    for entry in config.get("sources", []):
        if not entry.get("enabled"):
            continue
        source_id = entry["source_id"]
        if only_source is not None and source_id != only_source:
            continue

        source_path = Path(entry["path"]).expanduser()
        if not source_path.exists():
            missing = _empty_stats(source_id)
            missing.errors.append(f"{source_path}: configured source path does not exist")
            _merge_stats(results, source_id, missing)
            continue

        stat = scan_source(conn, source_id, source_path, config)
        _merge_stats(results, source_id, stat)

    return results


def scan_inbox(conn: sqlite3.Connection, config: dict) -> ScanStats:
    """Scan inbox-like locations (Downloads, 00_INBOX, gdrive staging) for new files.

    Args:
        conn: Open database connection.
        config: Loaded configuration; read for its optional `inbox_paths`.

    Returns:
        Combined stats across every existing inbox path, under `source_id`
        `"inbox"`.
    """
    raw_paths = config.get("inbox_paths")
    if raw_paths:
        candidates = [Path(p).expanduser() for p in raw_paths]
    else:
        vault_root = common.get_vault_root(config)
        candidates = [
            Path.home() / "Downloads",
            vault_root / "00_INBOX",
            vault_root / "00_Inbox_Staging" / "from_gdrive_legacy",
        ]

    combined: dict[str, ScanStats] = {}
    for path in candidates:
        if not path.exists():
            continue
        stat = scan_source(conn, "inbox", path, config)
        _merge_stats(combined, "inbox", stat)

    return combined.get("inbox", _empty_stats("inbox"))
