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

# Bundle types whose member is a directory the scan must not descend into:
# the directory itself is the unit, recorded as one row and copied as one tree.
_OPAQUE_FOLDER_BUNDLE_TYPES = frozenset({"asice_folder", "opaque_folder"})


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


def _upsert_and_count(conn: sqlite3.Connection, record: db.FileRecord, stats: ScanStats) -> None:
    """Persist `record` and attribute it to `stats.files_new` or `files_updated`.

    Args:
        conn: Open database connection.
        record: Record to upsert.
        stats: Stats object to update in place.
    """
    existing = conn.execute(
        "SELECT status, sha256, size_bytes FROM files WHERE source_id = ? AND source_path = ?",
        (record.source_id, record.source_path),
    ).fetchone()
    if existing is not None and existing["status"] == "applied":
        if (existing["sha256"], existing["size_bytes"]) != (record.sha256, record.size_bytes):
            stats.errors.append(f"Source changed after apply; keeping the indexed vault copy: {record.source_path}")
        return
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


def _record_folder_bundle(
    conn: sqlite3.Connection,
    source_id: str,
    path: Path,
    info: bundle.BundleInfo,
    stats: ScanStats,
) -> None:
    """Persist a whole directory as one opaque, unhashed entry.

    Used for a directory that must reach the vault intact rather than as its
    individual files: a signed `.asice` container, or a DICOM study export
    whose viewer resolves slices through its own index.

    Args:
        conn: Open database connection.
        source_id: Logical source `path` belongs to.
        path: Root directory of the bundle.
        info: Bundle membership for `path`.
        stats: Stats object to update in place; errors are appended, never raised.
    """
    try:
        size_bytes = common.dir_size(path)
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


def _list_scan_children(dir_path: Path, *, recursive: bool) -> list[Path]:
    """List candidates for bundle detection in this directory.

    Args:
        dir_path: Directory to list.
        recursive: If false, only admit regular files without following links.

    Returns:
        Direct children in name order.
    """
    if recursive:
        return sorted(dir_path.iterdir(), key=lambda path: path.name)
    with os.scandir(dir_path) as entries:
        return sorted(
            (Path(entry.path) for entry in entries if entry.is_file(follow_symlinks=False)),
            key=lambda path: path.name,
        )


def _scan_dir(
    conn: sqlite3.Connection,
    source_id: str,
    dir_path: Path,
    root: Path,
    visited_symlinks: set[Path],
    stats: ScanStats,
    *,
    recursive: bool,
) -> None:
    """Scan one directory's direct children and optionally its subdirectories.

    Args:
        conn: Open database connection.
        source_id: Logical source being scanned.
        dir_path: Directory to list.
        root: Resolved root of the whole scan, for the symlink-escape guard.
        visited_symlinks: Resolved targets of symlinks already followed in
            this scan, so a symlink cycle cannot recurse forever.
        stats: Stats object to update in place; errors are appended, never raised.
        recursive: Whether to traverse directories and follow in-scope links.
    """
    try:
        children = _list_scan_children(dir_path, recursive=recursive)
    except OSError as exc:
        stats.errors.append(f"{dir_path}: {exc}")
        return

    bundles = bundle.detect_bundles(children)
    stats.bundles_detected += len({info.bundle_id for info in bundles.values()})

    for child in children:
        info = bundles.get(child)
        if recursive:
            if child.is_symlink():
                target = _resolve_symlink(child)
                if target is None:
                    stats.errors.append(f"{child}: broken symlink")
                    continue
                if not _is_within(target, root) or target in visited_symlinks:
                    continue
                visited_symlinks.add(target)

            if info is not None and info.bundle_type in _OPAQUE_FOLDER_BUNDLE_TYPES:
                stats.files_seen += 1
                _record_folder_bundle(conn, source_id, child, info, stats)
                continue

            if child.is_dir():
                _scan_dir(conn, source_id, child, root, visited_symlinks, stats, recursive=True)
                continue

        stats.files_seen += 1
        _record_file(conn, source_id, child, info, stats)


def scan_source(
    conn: sqlite3.Connection, source_id: str, source_path: Path, config: dict, *, recursive: bool = True
) -> ScanStats:
    """Read-only scan of one source directory into the vault index.

    Args:
        conn: Open database connection.
        source_id: Logical source identifier (e.g. `work_mac`).
        source_path: Directory to walk.
        config: Loaded configuration; unused here but accepted for signature
            symmetry with `scan_all`/`scan_inbox`, which do need it.
        recursive: Whether to scan below the source directory. If false, only
            regular files directly in that directory are scanned.

    Returns:
        Aggregate stats for this source.
    """
    stats = ScanStats(source_id=source_id)
    _scan_dir(conn, source_id, source_path, source_path.resolve(), set(), stats, recursive=recursive)
    return stats


def _configured_sources(config: dict, only_source: str | None) -> list[tuple[str, Path, bool]]:
    """Read the scan bounds for enabled sources before scanning any files.

    Args:
        config: Loaded configuration with source entries.
        only_source: If set, only consider entries for this source ID.

    Returns:
        Tuples of source ID, root path, and whether to scan recursively.

    Raises:
        ValueError: If an enabled, selected entry has a non-boolean scan bound.
    """
    sources: list[tuple[str, Path, bool]] = []
    for entry in config.get("sources", []):
        if not entry.get("enabled"):
            continue
        source_id = entry["source_id"]
        if only_source is not None and source_id != only_source:
            continue
        recursive = entry.get("recursive", True)
        if not isinstance(recursive, bool):
            raise ValueError(f"Source {source_id!r} requires a boolean 'recursive' setting")
        sources.append((source_id, Path(entry["path"]).expanduser(), recursive))
    return sources


def scan_selected_files(
    conn: sqlite3.Connection, config: dict, source_id: str, paths: list[Path]
) -> dict[str, ScanStats]:
    """Scan selected files and their bundle partners within enabled sources.

    All selections are checked before the index is updated. Non-recursive
    sources authorize only direct children. Files inside opaque directory
    bundles and symlinked paths cannot be selected individually.

    Args:
        conn: Open database connection.
        config: Loaded configuration containing enabled sources.
        source_id: Existing source identifier used for the indexed records.
        paths: Files to scan; bundle partners are included automatically.

    Returns:
        Scan statistics keyed by source identifier.

    Raises:
        ValueError: If a selection or bundle cannot be safely scanned.
    """
    roots = [
        (Path(os.path.abspath(root)), recursive)
        for _, root, recursive in _configured_sources(config, source_id)
    ]
    if not roots:
        raise ValueError(f"No enabled source found for {source_id!r}")

    selected: dict[Path, bundle.BundleInfo | None] = {}
    bundles_by_parent: dict[Path, dict[Path, bundle.BundleInfo]] = {}
    for raw_path in paths:
        path = Path(os.path.abspath(raw_path.expanduser()))
        matching_roots = [
            (root, recursive) for root, recursive in roots
            if (_is_within(path, root) if recursive else path.parent == root)
        ]
        if not matching_roots:
            raise ValueError(f"Path is outside enabled sources for {source_id!r}: {path}")
        root, recursive = max(matching_roots, key=lambda entry: len(entry[0].parts))
        current = root
        for part in path.relative_to(root).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Symlinked paths cannot be selected: {current}")
            if current != path and current.is_dir():
                info = bundle.detect_bundles([current]).get(current)
                if info and info.bundle_type in _OPAQUE_FOLDER_BUNDLE_TYPES:
                    raise ValueError(f"Cannot select a file inside an opaque folder bundle: {current}")
        if not path.is_file():
            raise ValueError(f"Selected path is not a regular file: {path}")

        if path.parent not in bundles_by_parent:
            try:
                children = _list_scan_children(path.parent, recursive=recursive)
                bundles_by_parent[path.parent] = bundle.detect_bundles(children)
            except OSError as exc:
                raise ValueError(f"Cannot inspect bundle partners in {path.parent}: {exc}") from exc
        info = bundles_by_parent[path.parent].get(path)
        for member in info.members if info else [path]:
            if member.is_symlink() or not member.is_file():
                raise ValueError(f"Bundle partner is not a regular non-symlink file: {member}")
            existing = conn.execute(
                "SELECT status, bundle_id FROM files WHERE source_id = ? AND source_path = ?",
                (source_id, str(member)),
            ).fetchone()
            if existing is not None and existing["status"] == "applied" and info:
                if existing["bundle_id"] != info.bundle_id:
                    raise ValueError(f"Bundle membership changed for an applied file; review required: {member}")
            selected[member] = info

    stats = ScanStats(source_id=source_id)
    stats.bundles_detected = len({info.bundle_id for info in selected.values() if info})
    for path, info in sorted(selected.items()):
        stats.files_seen += 1
        _record_file(conn, source_id, path, info, stats)
    return {source_id: stats}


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

    Raises:
        ValueError: If a selected source has an invalid recursion setting.
    """
    results: dict[str, ScanStats] = {}
    for source_id, source_path, recursive in _configured_sources(config, only_source):
        if not source_path.exists():
            missing = _empty_stats(source_id)
            missing.errors.append(f"{source_path}: configured source path does not exist")
            _merge_stats(results, source_id, missing)
            continue

        stat = scan_source(conn, source_id, source_path, config, recursive=recursive)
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
