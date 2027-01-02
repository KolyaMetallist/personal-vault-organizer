"""Read-only filesystem scanning: walks configured sources into the vault index."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from scripts.core.domain.enums import FileStatus
from scripts.core.infra import common, db
from scripts.core.services import bundle

_OPAQUE_FOLDER_BUNDLE_TYPES = frozenset({"asice_folder", "opaque_folder"})


@dataclass
class ScanStats:
    """Outcome counters for one `scan_source` call (or a merge of several)."""

    source_id: str
    files_seen: int = 0
    files_new: int = 0
    files_updated: int = 0
    bundles_detected: int = 0
    errors: list[str] = field(default_factory=list)


def _ext_of(path: Path) -> str | None:
    """Extract a lowercased, dot-free extension for a `FileRecord`."""
    suffix = path.suffix.lower().lstrip(".")
    return suffix or None


def _is_within(path: Path, root: Path) -> bool:
    """Check whether `path` is `root` itself or lives somewhere under it."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _resolve_symlink(path: Path) -> Path | None:
    """Resolve a symlink's target, or return None if broken."""
    try:
        return path.resolve(strict=True)
    except OSError:
        return None


def _upsert_and_count(conn: sqlite3.Connection, record: db.FileRecord, stats: ScanStats) -> None:
    """Persist `record` and update `stats.files_new` or `stats.files_updated`."""
    existing = db.get_source_entry_state(conn, record.source_id, record.source_path)
    if existing is not None and existing["status"] == FileStatus.APPLIED.value:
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
    """Hash, date-stamp, and persist one ordinary file."""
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
        status=FileStatus.SCANNED.value,
    )
    _upsert_and_count(conn, record, stats)


def _record_folder_bundle(
    conn: sqlite3.Connection,
    source_id: str,
    path: Path,
    info: bundle.BundleInfo,
    stats: ScanStats,
) -> None:
    """Persist a whole directory as one opaque, unhashed entry."""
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
        status=FileStatus.SCANNED.value,
    )
    _upsert_and_count(conn, record, stats)


def _list_scan_children(dir_path: Path, *, recursive: bool) -> list[Path]:
    """List candidates for bundle detection in `dir_path`."""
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
    """Scan one directory's direct children and optionally its subdirectories."""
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
    conn: sqlite3.Connection, source_id: str, source_path: Path, config: common.VaultConfigInput, *, recursive: bool = True
) -> ScanStats:
    """Read-only scan of one source directory into the vault index.

    Args:
        conn: Open database connection.
        source_id: Logical source identifier.
        source_path: Directory to walk.
        config: Loaded configuration.
        recursive: Whether to scan subdirectories.

    Returns:
        Aggregate stats for this source.
    """
    stats = ScanStats(source_id=source_id)
    _scan_dir(conn, source_id, source_path, source_path.resolve(), set(), stats, recursive=recursive)
    return stats


def configured_sources(config: common.VaultConfigInput, only_source: str | None) -> list[tuple[str, Path, bool]]:
    """Read scan bounds for enabled sources before scanning any files.

    Args:
        config: Loaded `VaultConfig` or configuration mapping.
        only_source: Optional source ID filter.

    Returns:
        Tuples of `(source_id, root_path, recursive)`.

    Raises:
        ValueError: If an enabled selected entry has a non-boolean `recursive` flag.
    """
    sources: list[tuple[str, Path, bool]] = []
    for entry in common.ensure_config_dict(config).get("sources", []):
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
    conn: sqlite3.Connection, config: common.VaultConfigInput, source_id: str, paths: list[Path]
) -> dict[str, ScanStats]:
    """Scan selected files and their bundle partners within enabled sources.

    Args:
        conn: Open database connection.
        config: Loaded configuration containing enabled sources.
        source_id: Source identifier for indexed records.
        paths: Files to scan; bundle partners are included automatically.

    Returns:
        Scan statistics keyed by source identifier.

    Raises:
        ValueError: If a selection or bundle cannot be safely scanned.
    """
    roots = [(Path(os.path.abspath(root)), recursive) for _, root, recursive in configured_sources(config, source_id)]
    if not roots:
        raise ValueError(f"No enabled source found for {source_id!r}")

    selected: dict[Path, bundle.BundleInfo | None] = {}
    bundles_by_parent: dict[Path, dict[Path, bundle.BundleInfo]] = {}
    for raw_path in paths:
        path = Path(os.path.abspath(raw_path.expanduser()))
        matching_roots = [
            (root, recursive) for root, recursive in roots if (_is_within(path, root) if recursive else path.parent == root)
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
            existing = db.get_source_bundle_state(conn, source_id, str(member))
            if (
                existing is not None
                and existing["status"] == FileStatus.APPLIED.value
                and info
                and existing["bundle_id"] != info.bundle_id
            ):
                raise ValueError(f"Bundle membership changed for an applied file; review required: {member}")
            selected[member] = info

    stats = ScanStats(source_id=source_id)
    stats.bundles_detected = len({info.bundle_id for info in selected.values() if info})
    for path, info in sorted(selected.items()):
        stats.files_seen += 1
        _record_file(conn, source_id, path, info, stats)
    return {source_id: stats}


def _empty_stats(source_id: str) -> ScanStats:
    """Build a zeroed `ScanStats` for merging."""
    return ScanStats(source_id=source_id)


def _merge_stats(results: dict[str, ScanStats], source_id: str, stat: ScanStats) -> None:
    """Fold `stat` into `results[source_id]`, summing counters and errors."""
    if source_id not in results:
        results[source_id] = stat
        return
    existing = results[source_id]
    existing.files_seen += stat.files_seen
    existing.files_new += stat.files_new
    existing.files_updated += stat.files_updated
    existing.bundles_detected += stat.bundles_detected
    existing.errors.extend(stat.errors)


def scan_all(
    conn: sqlite3.Connection, config: common.VaultConfigInput, only_source: str | None = None
) -> dict[str, ScanStats]:
    """Scan every enabled configured source, merging stats by `source_id`.

    Args:
        conn: Open database connection.
        config: Loaded configuration.
        only_source: Optional source ID filter.

    Returns:
        Mapping of `source_id` to merged `ScanStats`.
    """
    results: dict[str, ScanStats] = {}
    for source_id, source_path, recursive in configured_sources(config, only_source):
        if not source_path.exists():
            missing = _empty_stats(source_id)
            missing.errors.append(f"{source_path}: configured source path does not exist")
            _merge_stats(results, source_id, missing)
            continue
        stat = scan_source(conn, source_id, source_path, config, recursive=recursive)
        _merge_stats(results, source_id, stat)
    return results


def scan_inbox(conn: sqlite3.Connection, config: common.VaultConfigInput) -> ScanStats:
    """Scan inbox-like locations for new files.

    Args:
        conn: Open database connection.
        config: Loaded `VaultConfig` or configuration mapping (`inbox_paths` optional).

    Returns:
        Combined stats under `source_id="inbox"`.
    """
    raw_paths = common.ensure_config_dict(config).get("inbox_paths")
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
