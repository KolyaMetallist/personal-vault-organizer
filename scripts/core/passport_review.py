"""Create a local, human-reviewed passport naming proposal without exporting OCR text."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from scripts.core import bundle, common, db, naming

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".pdf"}
_OCR_HELPER = Path(__file__).with_name("passport_ocr.swift")
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})_(.+)$")
_OPAQUE_SOURCE_STEM = re.compile(
    r"(?i)^(?:IMG|DSC|PXL|PIC|PHOTO|IMAGE|FILE|SCAN(?:NER)?|DOCUMENT)[-_ ]*\d*$|^\d+$"
)
_CANONICAL_FOLDER = re.compile(r"^((?:Domestic|International)_Passport_[1-9]\d*)(?:_(\d{4}))?$")


class PassportReviewError(Exception):
    """Raised when a local passport review cannot be safely created."""


def _movable_document_pairs(conn: sqlite3.Connection) -> dict[str, list[db.FileRecord]]:
    """Find complete, unsigned, co-located DOCX/PDF pairs in the index."""
    groups: dict[str, list[db.FileRecord]] = {}
    for record in db.iter_all(conn):
        if record.bundle_id is not None:
            groups.setdefault(record.bundle_id, []).append(record)

    eligible: dict[str, list[db.FileRecord]] = {}
    for bundle_id, records in groups.items():
        if len(records) != 2 or any(
            record.status != "applied"
            or record.is_signed_immutable
            or not record.target_rel_path
            or not record.target_file_name
            or naming.is_signature_artifact(record.file_name)
            or naming.is_signature_artifact(record.target_file_name)
            for record in records
        ):
            continue
        paths = [Path(record.source_path) for record in records]
        if (
            {path.suffix.lower() for path in paths} != {".docx", ".pdf"}
            or paths[0].stem != paths[1].stem
            or paths[0].parent != paths[1].parent
            or records[0].source_id != records[1].source_id
        ):
            continue
        eligible[bundle_id] = records
    return eligible


def _movable_documents_with_duplicate_companions(
    conn: sqlite3.Connection,
) -> dict[str, db.FileRecord]:
    """Find one applied DOCX/PDF member whose companion is only a duplicate record."""
    groups: dict[str, list[db.FileRecord]] = {}
    for record in db.iter_all(conn):
        if record.bundle_id is not None:
            groups.setdefault(record.bundle_id, []).append(record)

    eligible: dict[str, db.FileRecord] = {}
    for bundle_id, records in groups.items():
        if len(records) != 2:
            continue
        applied = [
            record for record in records
            if record.status == "applied"
            and not record.is_signed_immutable
            and record.target_rel_path
            and record.target_file_name
            and not naming.is_signature_artifact(record.file_name)
            and not naming.is_signature_artifact(record.target_file_name)
        ]
        duplicates = [
            record for record in records
            if record.status == "duplicate" and record.target_file_name is None
        ]
        if len(applied) != 1 or len(duplicates) != 1:
            continue
        paths = [Path(record.source_path) for record in records]
        if (
            {path.suffix.lower() for path in paths} != {".docx", ".pdf"}
            or paths[0].stem != paths[1].stem
            or paths[0].parent != paths[1].parent
            or records[0].source_id != records[1].source_id
        ):
            continue
        eligible[bundle_id] = applied[0]
    return eligible


def _legacy_folders(config: dict) -> dict[str, str]:
    """Return the private legacy-folder mapping from local configuration.

    Args:
        config: Loaded vault configuration.

    Returns:
        Legacy folder names mapped to canonical passport folder names without years.

    Raises:
        PassportReviewError: If the configured mapping is malformed.
    """
    mapping = (config.get("passport_review") or {}).get("legacy_folders") or {}
    if not isinstance(mapping, dict):
        raise PassportReviewError("passport_review.legacy_folders must be a mapping")
    for legacy, canonical in mapping.items():
        match = _CANONICAL_FOLDER.fullmatch(canonical) if isinstance(canonical, str) else None
        if not isinstance(legacy, str) or not legacy or match is None or match.group(2):
            raise PassportReviewError(
                f"Invalid passport_review.legacy_folders entry: {legacy!r} -> {canonical!r}"
            )
    return mapping


def _review_date(name: str, record: db.FileRecord) -> str | None:
    """Keep the indexed date or derive it from the original using vault naming rules."""
    for candidate in (name, naming.compute_target_file_name(record.file_name, record.created_at_orig)):
        match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:_|$)", Path(candidate).stem)
        if match:
            try:
                return date.fromisoformat(match.group(1)).isoformat()
            except ValueError:
                continue
    return None


_MAGIC_EXTENSIONS = {".pdf": b"%PDF-"}


def _restores_extension(source: Path, suggested_name: str) -> bool:
    """Allow adding a missing extension only when the file content proves its format."""
    magic = _MAGIC_EXTENSIONS.get(Path(suggested_name).suffix.casefold())
    if source.suffix or magic is None:
        return False
    with source.open("rb") as handle:
        return handle.read(len(magic)) == magic


def _document_date(value: object, label: Path) -> str | None:
    """Validate an optional reviewer-confirmed document date that replaces the indexed prefix."""
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise PassportReviewError(f"Invalid document_date for {label}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise PassportReviewError(f"Invalid document_date for {label}") from exc
    if parsed > date.today():
        raise PassportReviewError(f"document_date is in the future for {label}")
    return parsed.isoformat()


def _recognize(paths: list[Path]) -> list[dict[str, Any]]:
    """Recognize only coarse page attributes, locally, without returning OCR text.

    Args:
        paths: Files to analyze.

    Returns:
        One sanitized result per input file.

    Raises:
        PassportReviewError: If the local recognition helper fails.
    """
    try:
        result = subprocess.run(
            ["swift", str(_OCR_HELPER)],
            input=json.dumps([str(path) for path in paths]),
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PassportReviewError(f"Local OCR could not run: {exc}") from exc
    if result.returncode:
        raise PassportReviewError(f"Local OCR failed: {result.stderr.strip()}")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PassportReviewError("Local OCR returned invalid output") from exc
    if not isinstance(data, list) or len(data) != len(paths):
        raise PassportReviewError("Local OCR returned an incomplete result")
    if any(not isinstance(item, dict) or item.get("path") != str(path) for item, path in zip(data, paths)):
        raise PassportReviewError("Local OCR returned results for unexpected files")
    return data


def _suggest_name(name: str, pages: list[dict[str, Any]]) -> str | None:
    """Suggest a review-only name using recognized page attributes.

    Args:
        name: Existing file name.
        pages: Sanitized OCR page results.

    Returns:
        A proposed name, or None when no useful attribute was recognized.
    """
    if not pages:
        return None
    if len(pages) > 1:
        description = "Multi_page_scan"
    else:
        page = pages[0]
        descriptions = {
            "identity_page": "Identity_page",
            "cover_or_identity_page": "Cover_or_identity_page",
            "visa": "Visa",
            "border_stamps": "Border_stamps",
            "registration": "Registration",
        }
        description = descriptions.get(page.get("kind"))
        numbers = page.get("pageNumbers", [])
        if isinstance(numbers, list) and 1 <= len(numbers) <= 2 and all(
            type(number) is int and 1 <= number <= 48 for number in numbers
        ):
            suffix = "_".join(f"{number:02d}" for number in numbers)
            description = f"{description}_pages_{suffix}" if description else f"Pages_{suffix}"
        if description is None:
            return None
    path = Path(name)
    match = _DATE_PREFIX.match(path.stem)
    prefix, original = "", path.stem
    if match:
        try:
            date.fromisoformat(match.group(1))
        except ValueError:
            pass
        else:
            prefix, original = match.group(1) + "_", match.group(2)
    if _OPAQUE_SOURCE_STEM.fullmatch(original):
        original = ""
    elif original.casefold().startswith(description.casefold()):
        remainder = original[len(description):]
        if not remainder:
            original = ""
        elif remainder.startswith("__"):
            original = remainder[2:]
        elif re.fullmatch(r"_\d{1,2}", remainder):
            original = remainder
    original_suffix = (original if original.startswith("_") else f"__{original}") if original else ""
    return naming.fit_to_budget(f"{prefix}{description}{original_suffix}{path.suffix}")


def _ensure_unique_suggestions(entries: list[dict[str, Any]]) -> None:
    """Add deterministic numeric suffixes where proposals collide within a folder.

    Args:
        entries: Passport review records with optional suggested file names.
    """
    groups: dict[tuple[Path, str], list[dict[str, Any]]] = {}
    for entry in entries:
        name = entry["suggested_file_name"]
        if name is not None:
            key = (Path(entry["current_path"]).parent, name.casefold())
            groups.setdefault(key, []).append(entry)

    occupied = {key for key, group in groups.items() if len(group) == 1}
    for (parent, _), group in groups.items():
        if len(group) < 2:
            continue
        for index, entry in enumerate(group, start=1):
            path = Path(entry["suggested_file_name"])
            number = index
            while True:
                candidate = naming.fit_to_budget(f"{path.stem}_{number:02d}{path.suffix}")
                key = (parent, candidate.casefold())
                if key not in occupied:
                    entry["suggested_file_name"] = candidate
                    occupied.add(key)
                    break
                number += 1


def _source_is_vault_copy(record: db.FileRecord, vault_path: Path) -> bool:
    """Tell whether the indexed source original is the vault file itself.

    A source in an in-vault inbox (`00_INBOX`) is a separate file, so renaming
    or moving its vault copy leaves that original untouched.

    Args:
        record: Applied database record of the vault copy.
        vault_path: Current path of the vault copy.

    Returns:
        True when renaming `vault_path` would rename the source original.
    """
    return Path(record.source_path).expanduser().resolve() == vault_path.resolve()


def create_review(
    conn: sqlite3.Connection, config: dict, folder: str, report_path: Path, *, content_review: bool = False
) -> tuple[int, int, int]:
    """Create a private local review report; do not modify any vault files or records.

    Args:
        conn: Existing vault database connection.
        config: Loaded vault configuration.
        folder: Directory relative to the vault root.
        report_path: New report path, which must not already exist.
        content_review: Prepare candidates for manual content review without running OCR.

    Returns:
        Counts of files, proposals and recognition errors.

    Raises:
        PassportReviewError: If the scope, input, or report is unsafe.
    """
    relative = Path(folder)
    if relative.is_absolute() or not relative.parts or any(part in (".", "..") for part in relative.parts):
        raise PassportReviewError("Folder must be a non-empty path relative to the vault root")
    root = common.get_vault_root(config)
    selected = root / relative
    if not selected.is_dir() or selected.is_symlink() or not selected.resolve().is_relative_to(root):
        raise PassportReviewError("Folder must be an existing, non-symlink directory inside the vault")
    if any((root / Path(*relative.parts[:index])).is_symlink() for index in range(1, len(relative.parts))):
        raise PassportReviewError("Folder path must not traverse symlinks")
    if report_path.exists() or report_path.is_symlink():
        raise PassportReviewError("Report already exists; choose a new output path")

    files: list[Path] = []
    for path in selected.rglob("*"):
        if path.is_symlink():
            raise PassportReviewError("Scope contains a symlink; review it before proceeding")
        if path.is_file() and path.name != "README.md":
            files.append(path)
    files.sort()

    applied: dict[Path, list[db.FileRecord]] = {}
    for row in db.iter_all(conn, status="applied"):
        if row.target_rel_path and row.target_file_name:
            path = root / row.target_rel_path / row.target_file_name
            applied.setdefault(path, []).append(row)
    if content_review:
        scope_files = set(files)
        pairs = _movable_document_pairs(conn)
        duplicate_companions = _movable_documents_with_duplicate_companions(conn)
        eligible_pair_ids = {
            bundle_id for bundle_id, records in pairs.items()
            if all(
                (path := root / record.target_rel_path / record.target_file_name) in scope_files
                and len(applied.get(path, [])) == 1
                and not _source_is_vault_copy(record, path)
                and not bundle.has_pdf_signature_markers(path)
                for record in records
            )
        }
        eligible_pair_ids.update(
            bundle_id for bundle_id, record in duplicate_companions.items()
            if (path := root / record.target_rel_path / record.target_file_name) in scope_files
            and len(applied.get(path, [])) == 1
            and not _source_is_vault_copy(record, path)
            and not bundle.has_pdf_signature_markers(path)
        )
        files = [
            path for path in files
            if len(applied.get(path, [])) == 1
            and not applied[path][0].is_signed_immutable
            and (applied[path][0].bundle_id is None or applied[path][0].bundle_id in eligible_pair_ids)
            and not naming.is_signature_artifact(path.name)
            and not bundle.is_signed_adoc(path)
            and not bundle.has_pdf_signature_markers(path)
            and not _source_is_vault_copy(applied[path][0], path)
        ]
        if not files:
            raise PassportReviewError("No eligible indexed, unsigned files in this folder")
    candidates = [
        path for path in files
        if not content_review and path.suffix.lower() in _IMAGE_EXTENSIONS
        and not naming.is_signature_artifact(path.name)
        and not bundle.has_pdf_signature_markers(path)
        and not any(record.is_signed_immutable for record in applied.get(path, []))
    ]
    recognized = _recognize(candidates) if candidates else []
    by_path = dict(zip(candidates, recognized))
    entries: list[dict[str, Any]] = []
    for path in files:
        rows = applied.get(path, [])
        result = by_path.get(path)
        pages = result.get("pages", []) if result else []
        if content_review:
            error = None
        elif result is None:
            error = "Unsupported or signed file; left unchanged"
        elif len(rows) != 1:
            error = "File does not have exactly one applied database record"
        elif _source_is_vault_copy(rows[0], path):
            error = "Indexed source is this vault file; original must not be renamed"
        else:
            error = result.get("error")
        entries.append({
            "current_path": str(path.relative_to(root)),
            "sha256": common.sha256_file(path),
            "record_id": rows[0].id if len(rows) == 1 else None,
            "suggested_file_name": _suggest_name(path.name, pages) if not error else None,
            "pages": pages,
            "error": error,
            "requires_review": True,
        })
        if content_review:
            entries[-1]["date_prefix"] = _review_date(path.name, rows[0])
            entries[-1]["suggested_folder"] = None

    _ensure_unique_suggestions(entries)

    legacy_folders = {} if content_review else _legacy_folders(config)
    folder_entries: list[dict[str, Any]] = []
    for parent in ([selected] if content_review else sorted({path.parent for path in files})):
        relative_parent = str(parent.relative_to(root))
        years = {
            year
            for entry in entries if Path(entry["current_path"]).parent == Path(relative_parent)
            for page in entry["pages"] if page.get("kind") == "identity_page"
            for year in page.get("issueYears", []) if type(year) is int
        }
        name = legacy_folders.get(parent.name)
        existing_year = None
        if name is None:
            match = _CANONICAL_FOLDER.fullmatch(parent.name)
            if match:
                name = match.group(1)
                existing_year = match.group(2)
        if name and len(years) == 1:
            name = f"{name}_{next(iter(years))}"
        elif name and existing_year:
            name = f"{name}_{existing_year}"
        folder_entries.append({
            "current_path": relative_parent,
            "suggested_folder_name": parent.name if content_review else name,
            "possible_issue_years": sorted(years),
            "requires_review": True,
        })

    report = {"version": 1, "folder": folder, "folders": folder_entries, "entries": entries}
    if content_review:
        report["content_review"] = True
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(report_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise PassportReviewError(f"Cannot write review report: {exc}") from exc
    return (
        len(entries),
        sum(entry["suggested_file_name"] is not None for entry in entries),
        sum(entry["error"] is not None for entry in entries),
    )


def apply_review(
    conn: sqlite3.Connection,
    config: dict,
    report_path: Path,
    *,
    execute: bool = False,
    new_folders: list[str] | None = None,
) -> tuple[int, int]:
    """Apply a reviewed report to indexed vault copies, leaving source originals untouched.

    Args:
        conn: Open database connection.
        config: Loaded vault configuration.
        report_path: Private JSON report produced by `create_review`.
        execute: If false, validate and count changes without making them.
        new_folders: Optional list that receives vault folders a move would create.

    Returns:
        The number of files (renamed or moved) and folders (renamed) that would
        change or were changed.

    Raises:
        PassportReviewError: If report, paths, hashes, index records, or target names
            fail safety checks, or if an executed rename cannot be completed.
    """
    if report_path.is_symlink() or not report_path.is_file():
        raise PassportReviewError("Review report must be an existing regular, non-symlink file")
    if report_path.stat().st_mode & 0o777 != 0o600:
        raise PassportReviewError("Review report must have private permissions (0600)")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PassportReviewError(f"Cannot read review report: {exc}") from exc
    if not isinstance(report, dict) or report.get("version") != 1:
        raise PassportReviewError("Unsupported passport review report format")
    if report.get("applied") is True:
        raise PassportReviewError("This review report has already been applied")
    if not isinstance(report.get("entries"), list) or not report["entries"]:
        raise PassportReviewError("Review report contains no file entries")
    if not isinstance(report.get("folders"), list) or not report["folders"]:
        raise PassportReviewError("Review report contains no folder entries")
    content_review = report.get("content_review") is True

    def relative_path(value: object, label: str) -> Path:
        if not isinstance(value, str) or not value or "\\" in value:
            raise PassportReviewError(f"Invalid relative path in {label}")
        path = Path(value)
        if not path.parts or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
            raise PassportReviewError(f"Unsafe relative path in {label}")
        return path

    def name_component(value: object, label: str) -> str:
        if (
            not isinstance(value, str)
            or not value
            or value in (".", "..")
            or "/" in value
            or "\\" in value
            or "\x00" in value
            or any(ord(char) < 32 for char in value)
        ):
            raise PassportReviewError(f"Invalid file or folder name in {label}")
        return value

    root = common.get_vault_root(config)

    def checked_path(relative: Path) -> Path:
        current = root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise PassportReviewError(f"Refusing a path that traverses a symlink: {relative}")
        return current

    scope = relative_path(report.get("folder"), "report folder")
    folder_roots: dict[Path, Path] = {}
    folder_targets: set[str] = set()
    folder_source_keys: set[str] = set()
    for folder in report["folders"]:
        if not isinstance(folder, dict):
            raise PassportReviewError("Malformed folder entry in review report")
        current_rel = relative_path(folder.get("current_path"), "folder entry")
        new_name = name_component(folder.get("suggested_folder_name"), "folder entry")
        if current_rel != scope and scope not in current_rel.parents:
            raise PassportReviewError(f"Folder falls outside report scope: {current_rel}")
        current_path = checked_path(current_rel)
        if not current_path.is_dir():
            raise PassportReviewError(f"Folder no longer exists: {current_rel}")
        new_rel = current_rel.parent / new_name
        target_key = new_rel.as_posix().casefold()
        if target_key in folder_targets:
            raise PassportReviewError(f"Duplicate suggested folder name: {new_rel}")
        folder_targets.add(target_key)
        folder_source_keys.add(current_rel.as_posix().casefold())
        folder_roots[current_rel] = new_rel
    roots = list(folder_roots)
    if any(left in right.parents or right in left.parents for index, left in enumerate(roots) for right in roots[index + 1:]):
        raise PassportReviewError("Overlapping folder entries cannot be applied safely")
    for current_rel, new_rel in folder_roots.items():
        destination = checked_path(new_rel)
        if destination.exists() and new_rel.as_posix().casefold() not in folder_source_keys:
            raise PassportReviewError(f"Suggested folder already exists: {new_rel}")

    indexed_paths = {
        Path(record.target_rel_path) / record.target_file_name
        for record in db.iter_all(conn, status="applied")
        if record.target_rel_path and record.target_file_name
    }

    def move_folder(value: object, label: Path) -> Path | None:
        if value is None:
            return None
        if not content_review:
            raise PassportReviewError("Only content-review reports can move files")
        folder_rel = relative_path(value, f"suggested_folder of {label}")
        if any(part.startswith((".", "_")) for part in folder_rel.parts):
            raise PassportReviewError(f"Suggested folder is reserved or hidden: {folder_rel}")
        if any(parent in indexed_paths for parent in (folder_rel, *folder_rel.parents)):
            raise PassportReviewError(f"Suggested folder is inside an indexed file or bundle: {folder_rel}")
        existing = checked_path(folder_rel)
        if existing.exists() and not existing.is_dir():
            raise PassportReviewError(f"Suggested folder is not a directory: {folder_rel}")
        return folder_rel

    file_plans: list[dict[str, Any]] = []
    eligible_pairs = _movable_document_pairs(conn) if content_review else {}
    eligible_duplicate_companions = (
        _movable_documents_with_duplicate_companions(conn) if content_review else {}
    )
    pair_plans: dict[str, list[dict[str, Any]]] = {}
    duplicate_companion_plans: set[str] = set()
    listed_paths: set[Path] = set()
    record_ids: set[int] = set()
    target_paths: set[str] = set()
    source_paths: set[Path] = set()
    for entry in report["entries"]:
        if not isinstance(entry, dict) or entry.get("error") is not None:
            raise PassportReviewError("Every report entry must be error-free before applying")
        if entry.get("requires_review") is not True:
            raise PassportReviewError("Review report contains an entry not marked for human review")
        current_rel = relative_path(entry.get("current_path"), "file entry")
        suggested_name = entry.get("suggested_file_name")
        if suggested_name is not None:
            suggested_name = name_component(suggested_name, "file entry")
            if suggested_name.casefold() == "readme.md":
                raise PassportReviewError("README.md is reserved for generated documentation")
        file_id = entry.get("record_id")
        digest = entry.get("sha256")
        if type(file_id) is not int or file_id in record_ids:
            raise PassportReviewError(f"Invalid or duplicate database record id for {current_rel}")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise PassportReviewError(f"Invalid SHA-256 digest for {current_rel}")
        record_ids.add(file_id)
        if current_rel in listed_paths:
            raise PassportReviewError(f"Duplicate file path in report: {current_rel}")
        listed_paths.add(current_rel)

        matching_roots = [folder_rel for folder_rel in folder_roots if current_rel == folder_rel or folder_rel in current_rel.parents]
        if len(matching_roots) != 1:
            raise PassportReviewError(f"File is not covered by exactly one folder entry: {current_rel}")
        folder_rel = matching_roots[0]
        source = checked_path(current_rel)
        if not source.is_file():
            raise PassportReviewError(f"File no longer exists: {current_rel}")
        if bundle.is_signed_adoc(source):
            raise PassportReviewError(f"Signed ADOC container requires separate handling: {current_rel}")
        if bundle.has_pdf_signature_markers(source):
            raise PassportReviewError(f"PDF signature markers require separate handling: {current_rel}")
        if suggested_name is None:
            suggested_name = source.name
        if Path(suggested_name).suffix.casefold() != source.suffix.casefold() and not _restores_extension(
            source, suggested_name
        ):
            raise PassportReviewError(f"Suggested extension does not match the reviewed file: {current_rel}")
        if common.sha256_file(source) != digest:
            raise PassportReviewError(f"File changed since review: {current_rel}")
        record = db.get_by_id(conn, file_id)
        if (
            record is None
            or record.status != "applied"
            or record.is_signed_immutable
            or naming.is_signature_artifact(record.file_name)
            or (
                content_review and record.bundle_id is not None
                and record.bundle_id not in eligible_pairs
                and record.bundle_id not in eligible_duplicate_companions
            )
            or record.sha256 != digest
            or not record.target_rel_path
            or not record.target_file_name
            or Path(record.target_rel_path) / record.target_file_name != current_rel
        ):
            raise PassportReviewError(f"Database record no longer matches reviewed file: {current_rel}")
        if _source_is_vault_copy(record, root / current_rel):
            raise PassportReviewError(f"Refusing to rename a vault file that is its own source original: {current_rel}")
        if content_review and suggested_name != current_rel.name:
            if naming.fit_to_budget(suggested_name) != suggested_name:
                raise PassportReviewError(f"Suggested name exceeds naming limits: {suggested_name}")
            prefix = _document_date(entry.get("document_date"), current_rel) or _review_date(
                current_rel.name, record
            )
            if prefix and not Path(suggested_name).stem.startswith(f"{prefix}_"):
                raise PassportReviewError(f"Suggested name must use date prefix {prefix}_: {current_rel}")
            if not re.search(r"[^\W\d_]", Path(suggested_name).stem):
                raise PassportReviewError(f"Suggested name must describe its content: {current_rel}")

        target_folder = move_folder(entry.get("suggested_folder"), current_rel)
        if target_folder == current_rel.parent:
            target_folder = None
        if target_folder is not None and any(old != new for old, new in folder_roots.items()):
            raise PassportReviewError("Move files and rename folders in separate review reports")
        if target_folder is not None:
            new_rel = target_folder / suggested_name
        else:
            new_folder_rel = folder_roots[folder_rel]
            new_rel = new_folder_rel / current_rel.relative_to(folder_rel).parent / suggested_name
        target_key = new_rel.as_posix().casefold()
        if target_key in target_paths:
            raise PassportReviewError(f"Duplicate suggested file path: {new_rel}")
        target_paths.add(target_key)
        source_paths.add(current_rel)
        file_plan = {
            "current_rel": current_rel,
            "source": source,
            "new_name": suggested_name,
            "new_rel": new_rel,
            "record_id": file_id,
            "sha256": digest,
            "moved": target_folder is not None,
            "bundle_id": record.bundle_id,
        }
        file_plans.append(file_plan)
        if content_review and record.bundle_id in eligible_pairs:
            pair_plans.setdefault(record.bundle_id, []).append(file_plan)
        elif content_review and record.bundle_id in eligible_duplicate_companions:
            if eligible_duplicate_companions[record.bundle_id].id != record.id:
                raise PassportReviewError(f"Unexpected applied member in duplicate bundle: {current_rel}")
            duplicate_companion_plans.add(record.bundle_id)

    for bundle_id, plans in pair_plans.items():
        expected_ids = {record.id for record in eligible_pairs[bundle_id]}
        if {plan["record_id"] for plan in plans} != expected_ids:
            raise PassportReviewError("Both members of a DOCX/PDF pair must be included in the review")
        if len({plan["new_rel"].parent for plan in plans}) != 1:
            raise PassportReviewError("Both members of a DOCX/PDF pair must stay in the same folder")
        renamed = [plan["new_name"] != plan["current_rel"].name for plan in plans]
        if any(renamed):
            if not all(renamed):
                raise PassportReviewError("Both members of a DOCX/PDF pair must be renamed together")
            descriptions = {
                _DATE_PREFIX.sub(r"\2", Path(plan["new_name"]).stem).casefold() for plan in plans
            }
            if len(descriptions) != 1:
                raise PassportReviewError("Both members of a DOCX/PDF pair must use the same description")

    for record in db.iter_all(conn, status="applied"):
        if not record.target_rel_path or not record.target_file_name:
            continue
        indexed_rel = Path(record.target_rel_path) / record.target_file_name
        if any(
            (not content_review or folder_rel != new_rel)
            and (indexed_rel == folder_rel or folder_rel in indexed_rel.parents)
            for folder_rel, new_rel in folder_roots.items()
        ):
            if record.id not in record_ids:
                raise PassportReviewError(f"Vault index contains an unreviewed file: {indexed_rel}")

    actual_paths: set[Path] = set()
    for folder_rel, new_rel in folder_roots.items():
        if content_review and folder_rel == new_rel:
            continue
        for path in checked_path(folder_rel).rglob("*"):
            if path.is_symlink():
                raise PassportReviewError(f"Folder contains a symlink: {path.relative_to(root)}")
            if path.is_file() and path.name != "README.md":
                actual_paths.add(path.relative_to(root))
    required_paths = {
        path for path in listed_paths
        if any((not content_review or old != new) and old in path.parents for old, new in folder_roots.items())
    }
    if actual_paths != required_paths:
        raise PassportReviewError("Folder contents changed since review; create a fresh passport review report")

    for plan in file_plans:
        destination = checked_path(plan["new_rel"])
        intermediate = checked_path(plan["current_rel"].with_name(plan["new_name"]))
        if (destination.exists() and plan["new_rel"] not in source_paths) or (
            not plan["moved"] and intermediate.exists() and intermediate.relative_to(root) not in source_paths
        ):
            raise PassportReviewError(f"Suggested file already exists: {plan['new_rel']}")

    files_to_rename = sum(plan["moved"] or plan["source"].name != plan["new_name"] for plan in file_plans)
    missing_folders = sorted({
        str(folder) for plan in file_plans if plan["moved"]
        for folder in (plan["new_rel"].parent, *plan["new_rel"].parent.parents)
        if folder != Path(".") and not checked_path(folder).exists()
    })
    if new_folders is not None:
        new_folders.extend(missing_folders)
    folders_to_rename = sum(current != new for current, new in folder_roots.items())
    if files_to_rename == 0 and folders_to_rename == 0:
        return files_to_rename, folders_to_rename

    applied_report_path = report_path.with_name(f"{report_path.stem}-applied{report_path.suffix}")
    if applied_report_path.exists() or applied_report_path.is_symlink():
        raise PassportReviewError(f"Applied report already exists: {applied_report_path}")
    if not execute:
        return files_to_rename, folders_to_rename

    token = uuid.uuid4().hex
    staged_report_path = report_path.with_name(f".{applied_report_path.name}.{token}.tmp")
    report["applied"] = True
    for folder in report["folders"]:
        current_rel = Path(folder["current_path"])
        folder["applied_path"] = str(folder_roots[current_rel])
    for entry, plan in zip(report["entries"], file_plans):
        entry["applied_path"] = str(plan["new_rel"])
    try:
        fd = os.open(staged_report_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError as exc:
        raise PassportReviewError(f"Cannot prepare applied report: {exc}") from exc

    def move(source: Path, destination: Path) -> None:
        if destination.exists() or destination.is_symlink():
            raise PassportReviewError(f"Rename destination appeared during apply: {destination}")
        source.rename(destination)
        moves.append((source, destination))

    moves: list[tuple[Path, Path]] = []
    created_dirs: list[Path] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        current_pairs = _movable_document_pairs(conn) if pair_plans else {}
        if any(current_pairs.get(bundle_id) != eligible_pairs[bundle_id] for bundle_id in pair_plans):
            raise PassportReviewError("A DOCX/PDF pair changed during apply; create a fresh review")
        current_duplicate_companions = (
            _movable_documents_with_duplicate_companions(conn)
            if duplicate_companion_plans else {}
        )
        if any(
            current_duplicate_companions.get(bundle_id) != eligible_duplicate_companions[bundle_id]
            for bundle_id in duplicate_companion_plans
        ):
            raise PassportReviewError(
                "A duplicate-companion document bundle changed during apply; create a fresh review"
            )
        for plan in file_plans:
            if common.sha256_file(plan["source"]) != plan["sha256"]:
                raise PassportReviewError(f"File changed during apply: {plan['current_rel']}")

        for folder in sorted(missing_folders, key=lambda value: len(Path(value).parts)):
            directory = checked_path(Path(folder))
            directory.mkdir()
            created_dirs.append(directory)
        staged_files: list[tuple[Path, Path]] = []
        for index, plan in enumerate(file_plans):
            source = plan["source"]
            if source.name == plan["new_name"] and not plan["moved"]:
                continue
            temporary = source.with_name(f".passport-rename-{token}-{index}.tmp")
            move(source, temporary)
            final = root / plan["new_rel"] if plan["moved"] else source.with_name(plan["new_name"])
            staged_files.append((temporary, final))
        for temporary, destination in staged_files:
            move(temporary, destination)

        staged_folders: list[tuple[Path, Path]] = []
        for index, (current_rel, new_rel) in enumerate(folder_roots.items()):
            if current_rel == new_rel:
                continue
            current = root / current_rel
            temporary = current.with_name(f".passport-folder-{token}-{index}")
            move(current, temporary)
            staged_folders.append((temporary, root / new_rel))
        for temporary, destination in staged_folders:
            move(temporary, destination)

        for plan in file_plans:
            manual = ", classification_source = 'manual', confidence = 1.0" if plan["moved"] else ""
            cursor = conn.execute(
                f"UPDATE files SET target_rel_path = ?, target_file_name = ?{manual} "
                "WHERE id = ? AND status = 'applied'",
                (str(plan["new_rel"].parent), plan["new_name"], plan["record_id"]),
            )
            if cursor.rowcount != 1:
                raise PassportReviewError(f"Database record changed during apply: {plan['current_rel']}")
            if plan["bundle_id"] in duplicate_companion_plans:
                conn.execute(
                    "UPDATE files SET target_rel_path = ? "
                    "WHERE bundle_id = ? AND status = 'duplicate' AND target_file_name IS NULL",
                    (str(plan["new_rel"].parent), plan["bundle_id"]),
                )
        for current_rel, new_rel in folder_roots.items():
            db.record_folder_rename(conn, current_rel.as_posix(), new_rel.as_posix())
        move(staged_report_path, applied_report_path)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        rollback_errors: list[str] = []
        for source, destination in reversed(moves):
            try:
                if not destination.exists() or source.exists():
                    raise OSError(f"Cannot restore {source}")
                destination.rename(source)
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if staged_report_path.exists():
            try:
                staged_report_path.unlink()
            except OSError as cleanup_error:
                rollback_errors.append(str(cleanup_error))
        if rollback_errors:
            details = "; ".join(rollback_errors)
            raise PassportReviewError(f"Apply failed and rollback was incomplete: {details}") from exc
        if isinstance(exc, PassportReviewError):
            raise
        raise PassportReviewError(f"Apply failed; changes were rolled back: {exc}") from exc

    former_parents = {root / plan["current_rel"].parent for plan in file_plans if plan["moved"]}
    for parent in sorted(former_parents, key=lambda path: len(path.parts), reverse=True):
        if parent.exists():
            _remove_emptied_folder(root, parent)
    return files_to_rename, folders_to_rename


def _remove_emptied_folder(root: Path, directory: Path) -> None:
    """Remove a nested vault folder left with only its generated README after a move.

    Top-level taxonomy folders are kept even when empty.

    Args:
        root: Vault root.
        directory: Former parent folder of a moved file.
    """
    while directory != root and directory.parent != root:
        entries = list(directory.iterdir())
        readme = directory / "README.md"
        generated = readme.is_file() and "Auto-generated by `./bin/vault docs`." in readme.read_text(
            encoding="utf-8", errors="replace"
        )
        if entries and entries != [readme] or (entries and not generated):
            return
        if entries:
            readme.unlink()
        directory.rmdir()
        directory = directory.parent
