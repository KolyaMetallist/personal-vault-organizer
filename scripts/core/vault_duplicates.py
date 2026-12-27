"""Find and remove duplicate copies already placed inside the vault.

`dedup.py` stops duplicate *sources* from being imported; this module checks the
vault itself. Exact duplicates are grouped by SHA-256 read from disk. Similar
images (a resized copy or a JPEG export of a HEIC photo) are optionally clustered
by perceptual hash; they are deleted only after a reviewer lists them in `remove`.

Signed files and File Bundling members are protected: they can be the kept copy
but are never proposed for deletion. Files inside an indexed directory unit
(a DICOM export or an unpacked `.asice`) are skipped, because such a unit must
stay complete.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scripts.core import common, db

REPORT_VERSION = 1
SKIPPED_NAMES = frozenset({".DS_Store", "README.md", "00_CATALOG_INDEX.html"})
SKIPPED_TOP_DIRS = frozenset({"_META"})
QUARANTINE_PREFIX = "99_"
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "heic", "heif", "tif", "tiff", "bmp", "webp"})
DEFAULT_MAX_DISTANCE = 10
PHASH_SIZE = 16


class DuplicateError(Exception):
    """A duplicate review cannot be safely created or applied."""


@dataclass(frozen=True)
class VaultFile:
    """One regular file found in the vault, joined with its index record if any."""

    rel_path: str
    size: int
    sha256: str
    record_id: int | None
    protected: bool

    @property
    def keep_rank(self) -> tuple:
        """Sort key: the best copy to keep sorts first."""
        return (
            not self.protected,
            self.record_id is None,
            self.rel_path.startswith(QUARANTINE_PREFIX),
            self.rel_path.count("/"),
            self.rel_path,
        )


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _index_records(conn: sqlite3.Connection) -> dict[str, db.FileRecord]:
    """Map NFC vault-relative paths of applied records to their records."""
    records: dict[str, db.FileRecord] = {}
    for record in db.iter_all(conn, status="applied"):
        if record.target_rel_path and record.target_file_name:
            records[_nfc(f"{record.target_rel_path}/{record.target_file_name}")] = record
    return records


def _within(rel_path: str, folder: str | None) -> bool:
    return folder is None or rel_path == folder or rel_path.startswith(folder.rstrip("/") + "/")


def _iter_vault_files(root: Path, folder: str | None) -> list[tuple[str, Path]]:
    """List regular, non-generated vault files without following symlinks."""
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        if rel_dir == ".":
            dirnames[:] = [name for name in dirnames if name not in SKIPPED_TOP_DIRS]
        dirnames.sort()
        for name in sorted(filenames):
            if name in SKIPPED_NAMES or name.startswith("._"):
                continue
            path = base / name
            rel = _nfc(name if rel_dir == "." else f"{rel_dir}/{name}")
            if _within(rel, folder) and path.is_file() and not path.is_symlink():
                found.append((rel, path))
    return found


def _inside_directory_unit(rel_path: str, records: dict[str, db.FileRecord]) -> bool:
    """Check whether a parent directory is itself an indexed unit."""
    return any(str(parent) in records for parent in PurePosixPath(rel_path).parents if str(parent) != ".")


def scan_vault(conn: sqlite3.Connection, root: Path, folder: str | None = None) -> list[VaultFile]:
    """Hash every eligible vault file and join it with the applied index.

    Args:
        conn: Open index connection.
        root: Vault root.
        folder: Optional vault-relative folder to limit the scan.

    Returns:
        Vault files outside indexed directory units, sorted by path.
    """
    records = _index_records(conn)
    files: list[VaultFile] = []
    for rel, path in _iter_vault_files(root, folder):
        if _inside_directory_unit(rel, records):
            continue
        record = records.get(rel)
        files.append(
            VaultFile(
                rel_path=rel,
                size=path.stat().st_size,
                sha256=common.sha256_file(path),
                record_id=record.id if record else None,
                protected=bool(record and (record.is_signed_immutable or record.bundle_id)),
            )
        )
    return files


def exact_groups(files: list[VaultFile]) -> list[dict]:
    """Group identical files and propose one copy to keep in each group."""
    by_hash: dict[str, list[VaultFile]] = {}
    for item in files:
        by_hash.setdefault(item.sha256, []).append(item)
    groups: list[dict] = []
    for sha256, members in sorted(by_hash.items()):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda item: item.keep_rank)
        groups.append(
            {
                "sha256": sha256,
                "size_bytes": ordered[0].size,
                "keep": [item.rel_path for item in ordered[:1] + [m for m in ordered[1:] if m.protected]],
                "remove": [item.rel_path for item in ordered[1:] if not item.protected],
            }
        )
    return groups


def _phash(path: Path) -> tuple[int, int] | None:
    """Return a 256-bit perceptual hash and the pixel count, or None if unreadable."""
    try:
        import imagehash
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise DuplicateError("Perceptual matching needs Pillow and ImageHash; run `make install`") from exc
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    try:
        with Image.open(path) as image:
            pixels = image.width * image.height
            value = imagehash.phash(ImageOps.exif_transpose(image).convert("L"), hash_size=PHASH_SIZE)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return int(str(value), 16), pixels


def _find(parent: list[int], index: int) -> int:
    while parent[index] != index:
        parent[index] = parent[parent[index]]
        index = parent[index]
    return index


def similar_image_clusters(root: Path, files: list[VaultFile], max_distance: int) -> list[dict]:
    """Cluster visually similar, byte-different images for human review.

    Pairs within `max_distance` are joined transitively. Each cluster suggests
    keeping the largest image; `remove` stays empty until a reviewer fills it.

    Args:
        root: Vault root.
        files: Scanned vault files.
        max_distance: Largest Hamming distance (of 256 bits) still linked.

    Returns:
        Clusters sorted by their largest internal distance.
    """
    hashed: list[tuple[VaultFile, int, int]] = []
    for item in files:
        if PurePosixPath(item.rel_path).suffix.lower().lstrip(".") in IMAGE_EXTENSIONS:
            result = _phash(root / item.rel_path)
            if result is not None:
                hashed.append((item, *result))
    parent = list(range(len(hashed)))
    worst: dict[int, int] = {}
    for left in range(len(hashed)):
        for right in range(left + 1, len(hashed)):
            if hashed[left][0].sha256 == hashed[right][0].sha256:
                continue
            distance = (hashed[left][1] ^ hashed[right][1]).bit_count()
            if distance <= max_distance:
                a, b = _find(parent, left), _find(parent, right)
                parent[b] = a
                worst[a] = max(worst.get(a, 0), worst.pop(b, 0), distance)
    members: dict[int, list[tuple[VaultFile, int]]] = {}
    for index, (item, _, pixels) in enumerate(hashed):
        members.setdefault(_find(parent, index), []).append((item, pixels))
    clusters: list[dict] = []
    for root_index, group in members.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda entry: (-entry[1], -entry[0].size, entry[0].keep_rank))
        clusters.append(
            {
                "max_distance": worst[root_index],
                "members": [
                    {"path": item.rel_path, "sha256": item.sha256, "size_bytes": item.size, "pixels": pixels}
                    for item, pixels in group
                ],
                "keep": [group[0][0].rel_path],
                "remove": [],
            }
        )
    return sorted(clusters, key=lambda cluster: (cluster["max_distance"], cluster["keep"]))


def _write_new_private(path: Path, payload: dict) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise DuplicateError(f"Cannot create private report {path}: {exc}") from exc


def create_review(
    conn: sqlite3.Connection,
    config: dict,
    report: Path,
    *,
    folder: str | None = None,
    perceptual: bool = False,
    max_distance: int = DEFAULT_MAX_DISTANCE,
) -> dict:
    """Write a private, non-overwriting duplicate review report.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        report: New report path.
        folder: Optional vault-relative folder to limit the scan.
        perceptual: Also report visually similar images.
        max_distance: Perceptual-hash threshold.

    Returns:
        The written report payload.
    """
    root = common.get_vault_root(config)
    if not root.is_dir():
        raise DuplicateError(f"Vault root is not accessible: {root}")
    if folder is not None and not (root / folder).is_dir():
        raise DuplicateError(f"Vault folder does not exist: {folder}")
    files = scan_vault(conn, root, _nfc(folder) if folder else None)
    payload = {
        "version": REPORT_VERSION,
        "vault_root": str(root),
        "folder": folder,
        "scanned_files": len(files),
        "exact_groups": exact_groups(files),
        "similar_images": similar_image_clusters(root, files, max_distance) if perceptual else [],
    }
    _write_new_private(report, payload)
    return payload


def _reviewed_groups(payload: dict) -> list[tuple[list[str], list[str], dict[str, str]]]:
    """Normalize exact groups and similar clusters to (keep, remove, sha256 by path)."""
    groups: list[tuple[list[str], list[str], dict[str, str]]] = []
    for group in payload["exact_groups"]:
        sha256 = group.get("sha256")
        paths = (group.get("keep") or []) + (group.get("remove") or [])
        groups.append((group.get("keep"), group.get("remove"), {path: sha256 for path in paths}))
    for cluster in payload.get("similar_images") or []:
        if cluster.get("remove"):
            hashes = {member.get("path"): member.get("sha256") for member in cluster.get("members") or []}
            groups.append((cluster.get("keep"), cluster.get("remove"), hashes))
    return groups


def _verified_removals(root: Path, payload: dict, records: dict[str, db.FileRecord]) -> list[tuple[Path, str, str]]:
    """Recheck every reviewed group before anything is deleted."""
    removals: list[tuple[Path, str, str]] = []
    for keep, remove, hashes in _reviewed_groups(payload):
        if not isinstance(keep, list) or not isinstance(remove, list) or not keep:
            raise DuplicateError("Each reviewed group needs a nonempty keep list and a remove list")
        if set(keep) & set(remove):
            raise DuplicateError(f"A path is both kept and removed: {sorted(set(keep) & set(remove))}")
        for rel in keep + remove:
            path = root / rel
            if not isinstance(hashes.get(rel), str):
                raise DuplicateError(f"Reviewed path is not a member of its group: {rel}")
            if Path(rel).is_absolute() or ".." in Path(rel).parts or path.is_symlink() or not path.is_file():
                raise DuplicateError(f"Reviewed path is missing or unsafe: {rel}")
            if common.sha256_file(path) != hashes[rel]:
                raise DuplicateError(f"Content changed since review: {rel}")
        for rel in remove:
            record = records.get(_nfc(rel))
            if record and (record.is_signed_immutable or record.bundle_id):
                raise DuplicateError(f"Protected signed or bundled file cannot be removed: {rel}")
            removals.append((root / rel, _nfc(rel), hashes[rel]))
    removed = {rel for _, rel, _ in removals}
    if len(removed) != len(removals):
        raise DuplicateError("A path is listed for removal more than once")
    kept = {_nfc(rel) for keep, _, _ in _reviewed_groups(payload) for rel in keep}
    if kept & removed:
        raise DuplicateError(f"A kept path is removed by another group: {sorted(kept & removed)}")
    return removals


def apply_review(conn: sqlite3.Connection, config: dict, report: Path) -> int:
    """Delete reviewed duplicates and tombstone their index records.

    Exact groups use their proposed `remove` lists. Similar-image clusters are
    deleted only where a reviewer has filled `remove`. Index changes are committed only after every
    deletion succeeds.

    Args:
        conn: Open index connection.
        config: Loaded vault configuration.
        report: Reviewed report created by `create_review`.

    Returns:
        Number of deleted files.
    """
    try:
        payload = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DuplicateError(f"Cannot read duplicate report: {exc}") from exc
    root = common.get_vault_root(config)
    if (
        not isinstance(payload, dict)
        or payload.get("version") != REPORT_VERSION
        or payload.get("vault_root") != str(root)
        or not isinstance(payload.get("exact_groups"), list)
    ):
        raise DuplicateError("Invalid duplicate report or different vault root")
    records = _index_records(conn)
    removals = _verified_removals(root, payload, records)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for path, rel, sha256 in removals:
            record = records.get(rel)
            if record is not None:
                db.record_deleted_copy(conn, record.id, sha256)
            path.unlink()
        db.suppress_deleted_content(conn)
        conn.commit()
    except (OSError, sqlite3.Error) as exc:
        conn.rollback()
        raise DuplicateError(
            f"Deletion stopped: {exc}. Run `reconcile-missing` for any folder that lost files."
        ) from exc
    return len(removals)
