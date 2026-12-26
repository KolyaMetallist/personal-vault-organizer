"""File Bundling detection: signed containers and other inseparable file pairs.

Some files on disk must always travel together as one unit during migration -
cryptographically signed containers (`.asice`, `.p7s` + base file) and PDFs
with visible signature markers whose names must never change, and loosely paired
files (`.docx`+`.pdf`, `*_compressed`) that are easier to review side by side.
This module only detects and reports
on these groupings; `scripts.core.plan` is responsible for acting on them.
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

from scripts.core import db

_P7S_SUFFIX = ".p7s"
_ASICE_SUFFIX = ".asice"
_COMPRESSED_SUFFIX = "_compressed"
_PDF_SIGNATURE_MARKER = re.compile(rb"/ByteRange\s*\[|/(?:Type|FT)\s*/Sig\b")


@dataclass
class BundleInfo:
    """A group of files that must be moved - and, if signed, renamed - together.

    Attributes:
        bundle_id: Deterministic identifier shared by every member.
        members: Every path belonging to this bundle.
        is_signed_immutable: True for cryptographically signed bundles whose
            file names must never change.
        bundle_type: One of `asice_folder`, `asice_file`, `p7s_pair`,
            `adoc_file`, `signed_pdf`, `docx_pdf`, `compressed_pair`, `opaque_folder`.
    """

    bundle_id: str
    members: list[Path]
    is_signed_immutable: bool
    bundle_type: str


def _make_bundle_id(members: list[Path]) -> str:
    """Derive a deterministic bundle id from its members' paths.

    Args:
        members: Paths belonging to the bundle.

    Returns:
        A 16-character hex digest, stable across repeated detection runs
        regardless of the order `members` is given in.
    """
    joined = "\n".join(sorted(str(member) for member in members))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _make_bundle(members: list[Path], *, is_signed_immutable: bool, bundle_type: str) -> BundleInfo:
    """Build a `BundleInfo` with a deterministic id for a set of members.

    Args:
        members: Paths belonging to the bundle.
        is_signed_immutable: Whether member file names must never change.
        bundle_type: One of the `BundleInfo.bundle_type` values.

    Returns:
        The constructed `BundleInfo`, with `members` sorted for determinism.
    """
    ordered = sorted(members, key=str)
    return BundleInfo(
        bundle_id=_make_bundle_id(ordered),
        members=ordered,
        is_signed_immutable=is_signed_immutable,
        bundle_type=bundle_type,
    )


def _has_suffix(path: Path, suffix: str) -> bool:
    """Check whether any of a path's extension segments is `suffix`.

    `Path.suffix` returns only the final segment, so a signed container that
    was re-wrapped or exported - `report.pdf.asice.zip`,
    `filing.docx.p7s.signs.pdf` - reads as a plain `.zip`/`.pdf` and loses its
    signature protection. Checking every segment keeps those recognized.

    Args:
        path: Path to inspect.
        suffix: Lowercase extension to look for, including the leading dot.

    Returns:
        True if any extension segment matches.
    """
    return any(segment.lower() == suffix for segment in path.suffixes)


def _detect_asice(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Apply the `.asice` folder/file rules (priority 1 and 2).

    Args:
        paths: Candidate paths to inspect.
        consumed: Paths already claimed by a higher-priority rule; updated
            in place with any paths this rule claims.
        result: Output mapping being built; updated in place.
    """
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
    """Treat archive-format ADOC files as immutable signed containers."""
    if path.suffix.lower() != ".adoc" or not path.is_file():
        return False
    if zipfile.is_zipfile(path):
        return True
    with path.open("rb") as handle:
        return handle.read(2) == b"PK"


def has_pdf_signature_markers(path: Path) -> bool:
    """Conservatively identify visible PDF signature markers without validating them.

    Absence of markers does not establish that a PDF is unsigned.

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
    """Check whether a directory is a DICOM study export with a bundled viewer.

    A scanner writes a CD image: the slices, a `DICOMDIR` index naming them,
    and a small Java viewer that reads that index. Copied file by file into a
    flat folder the study still has every byte but no longer opens, so the
    directory has to travel as one unit.

    Args:
        path: Path to inspect.

    Returns:
        True if `path` is a directory holding a `DICOMDIR` index.
    """
    if not path.is_dir():
        return False
    try:
        return any(child.name.upper() == "DICOMDIR" for child in path.iterdir())
    except OSError:
        return False


def _detect_dicom_export(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Claim a DICOM study export directory as one opaque unit.

    Not `is_signed_immutable`: nothing here is signed. The name is preserved
    for a different reason - the viewer resolves its slices through a
    `DICOMDIR` index, so renaming or flattening the tree breaks it.

    Args:
        paths: Candidate paths to inspect.
        consumed: Paths already claimed by a higher-priority rule; updated
            in place with any paths this rule claims.
        result: Output mapping being built; updated in place.
    """
    for path in paths:
        if path in consumed or not _is_dicom_export(path):
            continue
        result[path] = _make_bundle([path], is_signed_immutable=False, bundle_type="opaque_folder")
        consumed.add(path)


def _detect_p7s(paths: list[Path], consumed: set[Path], result: dict[Path, BundleInfo]) -> None:
    """Apply the `.p7s` + base file rule (priority 3).

    Args:
        paths: Candidate paths to inspect, siblings in one directory.
        consumed: Paths already claimed by a higher-priority rule; updated
            in place with any paths this rule claims.
        result: Output mapping being built; updated in place.
    """
    by_name = {path.name: path for path in paths}
    for path in paths:
        if path in consumed or not _has_suffix(path, _P7S_SUFFIX):
            continue
        # Only a name *ending* in `.p7s` is a detached signature with a base
        # file to pair with. One where `.p7s` sits mid-name is an exported
        # artifact that already contains what it signs, so it stands alone -
        # still immutable, just not half of a pair.
        base_path = by_name.get(path.name[: -len(path.suffix)]) if path.suffix.lower() == _P7S_SUFFIX else None
        if base_path is not None and base_path not in consumed:
            members = [path, base_path]
            if base_path.suffix.lower() == ".pdf":
                partner = next((
                    sibling for sibling in paths
                    if sibling not in consumed and sibling.stem == base_path.stem
                    and sibling.suffix.lower() == ".docx" and not sibling.is_symlink() and sibling.is_file()
                ), None)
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
    """Protect PDFs with visible signature markers and same-stem DOCX partners.

    Args:
        paths: Candidate siblings to inspect.
        consumed: Previously claimed paths, updated in place.
        result: Output mapping, updated for each protected bundle.
    """
    docx_by_stem = {
        path.stem: path for path in paths
        if path not in consumed and not path.is_symlink() and path.is_file() and path.suffix.lower() == ".docx"
    }
    for path in paths:
        if (
            path in consumed or path.is_symlink() or not path.is_file()
            or path.suffix.lower() != ".pdf" or not has_pdf_signature_markers(path)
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
    """Apply the `.docx` + `.pdf` same-stem rule (priority 4).

    Args:
        paths: Candidate paths to inspect, siblings in one directory.
        consumed: Paths already claimed by a higher-priority rule; updated
            in place with any paths this rule claims.
        result: Output mapping being built; updated in place.
    """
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
    """Apply the `*_compressed` sibling rule (priority 5).

    Args:
        paths: Candidate paths to inspect, siblings in one directory.
        consumed: Paths already claimed by a higher-priority rule; updated
            in place with any paths this rule claims.
        result: Output mapping being built; updated in place.
    """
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
    """Group paths that must be moved - and, if signed, renamed - together.

    Intended to be called once per directory with that directory's direct
    children, since every pairing rule only matches siblings in the same
    parent directory; paths from different parents are grouped separately
    and can never end up in the same bundle.

    Args:
        paths: Candidate paths to inspect.

    Returns:
        A mapping from each bundled path to its `BundleInfo`. A path with no
        bundle is simply absent from the mapping.
    """
    by_parent: dict[Path, list[Path]] = {}
    for path in paths:
        by_parent.setdefault(path.parent, []).append(path)

    result: dict[Path, BundleInfo] = {}
    for siblings in by_parent.values():
        consumed: set[Path] = set()
        _detect_asice(siblings, consumed, result)
        _detect_adoc(siblings, consumed, result)
        _detect_dicom_export(siblings, consumed, result)
        _detect_p7s(siblings, consumed, result)
        _detect_signed_pdf(siblings, consumed, result)
        _detect_docx_pdf(siblings, consumed, result)
        _detect_compressed_pair(siblings, consumed, result)

    return result


def validate_bundle_integrity(conn: sqlite3.Connection) -> list[str]:
    """Check that every persisted bundle is internally consistent.

    Pure read: this never modifies the database or the filesystem. Enforcing
    consistency (e.g. aligning `target_rel_path` across members) is
    `scripts.core.plan`'s job.

    Args:
        conn: Open database connection.

    Returns:
        Human-readable warnings, one per inconsistency found; empty if every
        bundle is consistent.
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
