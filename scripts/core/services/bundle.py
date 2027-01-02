"""File Bundling detection: signed containers and other inseparable file pairs.

Some files on disk must always travel together as one unit during migration -
cryptographically signed containers (`.asice`, `.p7s` + base file) and PDFs
with visible signature markers whose names must never change, and loosely paired
files (`.docx`+`.pdf`, `*_compressed`) that are easier to review side by side.
This module detects and validates these groupings; `plan` enforces them.
"""

from __future__ import annotations

import hashlib
import mmap
import os
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from pathlib import Path

from scripts.core.infra import db

_P7S_SUFFIX = ".p7s"
_ASICE_SUFFIX = ".asice"
_COMPRESSED_SUFFIX = "_compressed"
_PDF_SIGNATURE_MARKER = re.compile(rb"/ByteRange\s*\[|/(?:Type|FT)\s*/Sig\b")


@dataclass
class BundleInfo:
    """A group of files that must be moved - and, if signed, renamed - together."""

    bundle_id: str
    members: list[Path]
    is_signed_immutable: bool
    bundle_type: str


def _make_bundle_id(members: list[Path]) -> str:
    """Derive a deterministic 16-char SHA-256 id from sorted member paths."""
    joined = "\n".join(sorted(str(member) for member in members))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _make_bundle(members: list[Path], *, is_signed_immutable: bool, bundle_type: str) -> BundleInfo:
    """Build a `BundleInfo` with sorted members and a deterministic id."""
    ordered = sorted(members, key=str)
    return BundleInfo(
        bundle_id=_make_bundle_id(ordered),
        members=ordered,
        is_signed_immutable=is_signed_immutable,
        bundle_type=bundle_type,
    )


def _has_suffix(path: Path, suffix: str) -> bool:
    """Check whether any extension segment of `path` equals `suffix`."""
    return any(segment.lower() == suffix for segment in path.suffixes)


def _detect_asice(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Claim `.asice` folders and files as signed immutable units."""
    for path in paths:
        if path in consumed or not _has_suffix(path, _ASICE_SUFFIX):
            continue
        info = _make_bundle(
            [path],
            is_signed_immutable=True,
            bundle_type="asice_folder" if path.is_dir() else "asice_file",
        )
        result[path] = info
        consumed.add(path)


def is_signed_adoc(path: Path) -> bool:
    """Treat archive-format ADOC files as immutable signed containers.

    Args:
        path: File path to inspect.

    Returns:
        True if the file is a ZIP-format `.adoc` container.
    """
    if path.suffix.lower() != ".adoc" or not path.is_file():
        return False
    if zipfile.is_zipfile(path):
        return True
    with path.open("rb") as handle:
        return handle.read(2) == b"PK"


def has_pdf_signature_markers(path: Path) -> bool:
    """Conservatively identify visible PDF signature markers without validating them.

    Args:
        path: File to inspect.

    Returns:
        Whether a PDF contains a visible signature-related marker.

    Raises:
        OSError: If a PDF cannot be read.
    """
    if path.suffix.lower() != ".pdf":
        return False
    with path.open("rb") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            return False
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as contents:
            return _PDF_SIGNATURE_MARKER.search(contents) is not None


def _detect_adoc(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Protect ADOC containers without treating plain-text AsciiDoc as signed."""
    for path in paths:
        if path not in consumed and is_signed_adoc(path):
            result[path] = _make_bundle([path], is_signed_immutable=True, bundle_type="adoc_file")
            consumed.add(path)


def _is_dicom_export(path: Path) -> bool:
    """Check whether a directory is a DICOM study export holding a `DICOMDIR` index."""
    if not path.is_dir():
        return False
    try:
        return any(child.name.upper() == "DICOMDIR" for child in path.iterdir())
    except OSError:
        return False


def _detect_dicom_export(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Claim a DICOM study export directory as one opaque unit."""
    for path in paths:
        if path in consumed or not _is_dicom_export(path):
            continue
        result[path] = _make_bundle([path], is_signed_immutable=False, bundle_type="opaque_folder")
        consumed.add(path)


def _detect_p7s(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Apply the `.p7s` + base file (and optional DOCX partner) rule."""
    by_name = {path.name: path for path in paths}
    for path in paths:
        if path in consumed or not _has_suffix(path, _P7S_SUFFIX):
            continue
        base_path = by_name.get(path.name[: -len(path.suffix)]) if path.suffix.lower() == _P7S_SUFFIX else None
        if base_path is not None and base_path not in consumed:
            members = [path, base_path]
            if base_path.suffix.lower() == ".pdf":
                partner = next(
                    (
                        sibling
                        for sibling in paths
                        if sibling not in consumed
                        and sibling.stem == base_path.stem
                        and sibling.suffix.lower() == ".docx"
                        and not sibling.is_symlink()
                        and sibling.is_file()
                    ),
                    None,
                )
                if partner is not None:
                    members.append(partner)
            info = _make_bundle(members, is_signed_immutable=True, bundle_type="p7s_pair")
            for member in members:
                result[member] = info
                consumed.add(member)
        else:
            info = _make_bundle([path], is_signed_immutable=True, bundle_type="p7s_pair")
            result[path] = info
            consumed.add(path)


def _detect_signed_pdf(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Protect PDFs with visible signature markers and same-stem DOCX partners."""
    docx_by_stem = {
        path.stem: path
        for path in paths
        if path not in consumed and not path.is_symlink() and path.is_file() and path.suffix.lower() == ".docx"
    }
    for path in paths:
        if (
            path in consumed
            or path.is_symlink()
            or not path.is_file()
            or path.suffix.lower() != ".pdf"
            or not has_pdf_signature_markers(path)
        ):
            continue
        members = [path]
        partner = docx_by_stem.get(path.stem)
        if partner is not None and partner not in consumed:
            members.append(partner)
        info = _make_bundle(members, is_signed_immutable=True, bundle_type="signed_pdf")
        for member in members:
            result[member] = info
            consumed.add(member)


def _detect_docx_pdf(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Apply the `.docx` + `.pdf` same-stem rule."""
    by_stem: dict[str, list[Path]] = {}
    for path in paths:
        if path in consumed or path.is_dir():
            continue
        by_stem.setdefault(path.stem, []).append(path)

    for group in by_stem.values():
        docx = next((p for p in group if p.suffix.lower() == ".docx"), None)
        pdf = next((p for p in group if p.suffix.lower() == ".pdf"), None)
        if docx is None or pdf is None:
            continue
        info = _make_bundle([docx, pdf], is_signed_immutable=False, bundle_type="docx_pdf")
        result[docx] = info
        result[pdf] = info
        consumed.add(docx)
        consumed.add(pdf)


def _detect_compressed_pair(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Apply the `*_compressed` sibling rule."""
    candidates = [path for path in paths if path not in consumed and not path.is_dir()]
    by_stem: dict[str, list[Path]] = {}
    for path in candidates:
        by_stem.setdefault(path.stem, []).append(path)

    for path in candidates:
        if path in consumed or not path.stem.endswith(_COMPRESSED_SUFFIX):
            continue
        base_stem = path.stem[: -len(_COMPRESSED_SUFFIX)]
        if not base_stem:
            continue
        partners = [p for p in by_stem.get(base_stem, []) if p not in consumed]
        if not partners:
            continue
        same_ext = [p for p in partners if p.suffix.lower() == path.suffix.lower()]
        partner = same_ext[0] if same_ext else sorted(partners, key=str)[0]
        info = _make_bundle([path, partner], is_signed_immutable=False, bundle_type="compressed_pair")
        result[path] = info
        result[partner] = info
        consumed.add(path)
        consumed.add(partner)


def detect_bundles(paths: list[Path]) -> dict[Path, BundleInfo]:
    """Group sibling paths that must travel together.

    Args:
        paths: Candidate paths to inspect.

    Returns:
        Mapping from each bundled path to its `BundleInfo`.
    """
    by_parent: dict[Path, list[Path]] = {}
    for path in paths:
        by_parent.setdefault(path.parent, []).append(path)

    result: dict[Path, BundleInfo] = {}
    for siblings in by_parent.values():
        consumed: set[Path] = set()
        for detector in (
            _detect_asice,
            _detect_adoc,
            _detect_dicom_export,
            _detect_p7s,
            _detect_signed_pdf,
            _detect_docx_pdf,
            _detect_compressed_pair,
        ):
            detector(siblings, consumed, result)

    return result


def validate_bundle_integrity(conn: sqlite3.Connection) -> list[str]:
    """Check that every persisted bundle is internally consistent.

    Args:
        conn: Open database connection.

    Returns:
        Human-readable warnings, one per inconsistency found.
    """
    groups: dict[str, list[db.FileRecord]] = {}
    for record in db.iter_all(conn):
        if record.bundle_id is None:
            continue
        groups.setdefault(record.bundle_id, []).append(record)

    warnings: list[str] = []
    for bundle_id, records in groups.items():
        member_paths = [record.source_path for record in records]
        target_rel_paths = {record.target_rel_path for record in records}
        if len(target_rel_paths) > 1:
            warnings.append(
                f"Bundle {bundle_id} has inconsistent target_rel_path {sorted(target_rel_paths, key=str)} "
                f"across members {member_paths}."
            )
        for record in records:
            if record.is_signed_immutable and record.target_file_name not in (None, record.file_name):
                warnings.append(
                    f"Bundle {bundle_id} member {record.source_path} is signed-immutable but "
                    f"target_file_name {record.target_file_name!r} differs from file_name {record.file_name!r}."
                )

    return warnings
