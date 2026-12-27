"""Review, move and optionally rename protected vault copies, keeping their signature extension chains."""

from __future__ import annotations

import ctypes
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from scripts.core import bundle, common, db, naming


class SignedMoveError(Exception):
    """A protected-file review or move could not be completed safely."""


def _relative(value: object) -> Path:
    """Validate a non-hidden, vault-relative path from a review report.

    Args:
        value: Untrusted path value from the report.

    Returns:
        A validated relative path.

    Raises:
        SignedMoveError: If the value is invalid or unsafe.
    """
    if not isinstance(value, str) or not value or "\\" in value:
        raise SignedMoveError("Invalid relative path")
    path = Path(value)
    if not path.parts or path.is_absolute() or any(
        part in (".", "..") or part.startswith((".", "_")) for part in path.parts
    ):
        raise SignedMoveError(f"Unsafe relative path: {value}")
    return path


def _checked(root: Path, relative: Path) -> Path:
    """Resolve a vault path without following symlinks.

    Args:
        root: Resolved vault root.
        relative: Validated path relative to the vault.

    Returns:
        The absolute vault path.

    Raises:
        SignedMoveError: If any component is a symlink.
    """
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise SignedMoveError(f"Symlink in vault path: {relative}")
    return current


def _protected(path: Path, record: db.FileRecord) -> bool:
    """Identify a candidate without claiming that a signature is valid.

    Args:
        path: Vault copy to inspect.
        record: Corresponding index record.

    Returns:
        Whether the file has an indexed or locally detected protection marker.
    """
    return (
        record.is_signed_immutable
        or naming.is_signature_artifact(path.name)
        or bundle.is_signed_adoc(path)
        or bundle.has_pdf_signature_markers(path)
    )


_DOCUMENT_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".odt", ".xml", ".txt", ".rtf", ".xls", ".xlsx", ".jpg", ".jpeg", ".png",
})


def _protected_suffix(name: str) -> str:
    """Return the extension chain a protected rename must keep, e.g. `.pdf.asice` or `.p7s.pdf`.

    Args:
        name: Current file name.

    Returns:
        The signature suffix with its signed-document extension, or the last suffix.
    """
    suffixes = Path(name).suffixes
    for index, suffix in enumerate(suffixes):
        if suffix.lower() in naming.SIGNATURE_SUFFIXES:
            if index and suffixes[index - 1].lower() in _DOCUMENT_SUFFIXES:
                index -= 1
            return "".join(suffixes[index:])
    return Path(name).suffix


def _suggested_name(value: object, source: Path) -> str:
    """Validate an optional reviewer-chosen name that keeps the protected extension chain.

    Args:
        value: Untrusted `suggested_file_name` from the report, or None.
        source: Current vault copy.

    Returns:
        The validated new file name (the current name when unset).

    Raises:
        SignedMoveError: If the name is unsafe or changes the extension chain.
    """
    if value is None:
        return source.name
    if (
        not isinstance(value, str) or not value or "/" in value or "\\" in value
        or value.startswith((".", "_")) or value.casefold() == "readme.md"
    ):
        raise SignedMoveError(f"Invalid suggested file name for {source.name}")
    chain = _protected_suffix(source.name)
    if not value.casefold().endswith(chain.casefold()) or len(value) == len(chain):
        raise SignedMoveError(f"Suggested name must keep the {chain} extension chain: {source.name}")
    if naming.fit_to_budget(value) != value:
        raise SignedMoveError(f"Suggested name exceeds naming limits: {value}")
    return value


def _base_name(name: str) -> str:
    """Return the name without its protected extension chain."""
    return name[: len(name) - len(_protected_suffix(name))]


def _exclusive_move(source: Path, destination: Path) -> None:
    """Move a file without overwriting an existing destination.

    Args:
        source: Existing file or journal.
        destination: New path on the same filesystem.

    Raises:
        SignedMoveError: If the platform cannot perform an exclusive rename.
        OSError: If the rename fails.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        try:
            rename = libc.renamex_np
        except AttributeError as exc:
            raise SignedMoveError("Exclusive rename is unavailable on this system") from exc
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(destination), 0x00000004)
    elif sys.platform.startswith("linux"):
        try:
            rename = libc.renameat2
        except AttributeError as exc:
            raise SignedMoveError("Exclusive rename is unavailable on this system") from exc
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    else:
        raise SignedMoveError("Exclusive rename is unsupported on this system")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _write_private(path: Path, data: dict) -> None:
    """Write a new private and flushed review or recovery journal.

    Args:
        path: New report path, which must not exist.
        data: JSON-serializable report or journal.

    Raises:
        OSError: If creation or synchronization fails.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    """Persist directory entry changes or fail before assuming durability.

    Args:
        path: Directory whose entries changed.

    Raises:
        OSError: If the directory cannot be synchronized.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_review(
    conn: sqlite3.Connection, config: dict, folder: str, report_path: Path, *, include: list[str] | None = None
) -> int:
    """Create a private manifest of protected indexed files and their bundle partners.

    Args:
        conn: Open vault index.
        config: Loaded vault configuration.
        folder: Vault-relative folder to review.
        report_path: New private report path.
        include: Explicitly reviewed companion paths relative to the vault root.

    Returns:
        Number of protected files and bundle partners included.

    Raises:
        SignedMoveError: If the scope, bundle, or index is unsafe.
        OSError: If files cannot be read or the report cannot be written.
    """
    root = common.get_vault_root(config)
    scope = _relative(folder)
    selected = _checked(root, scope)
    if not selected.is_dir():
        raise SignedMoveError("Review folder does not exist")
    if report_path.exists() or report_path.is_symlink():
        raise SignedMoveError("Report already exists")

    records = list(db.iter_all(conn))
    indexed: dict[Path, list[db.FileRecord]] = {}
    for record in records:
        if record.status == "applied" and record.target_rel_path and record.target_file_name:
            indexed.setdefault(Path(record.target_rel_path) / record.target_file_name, []).append(record)
    # Legacy records may point at an unpacked signature container directory; its
    # contents belong to that record and stay with it.
    containers = {root / relative for relative in indexed if (root / relative).is_dir()}
    paths: list[Path] = []
    for path in selected.rglob("*"):
        if path.is_symlink():
            raise SignedMoveError(f"Symlink in review scope: {path.relative_to(root)}")
        if containers.intersection(path.parents):
            continue
        if path.is_file() and path.name != "README.md":
            paths.append(path)
    detected = bundle.detect_bundles(paths)
    candidates: set[Path] = set()
    for path in paths:
        relative = path.relative_to(root)
        matches = indexed.get(relative, [])
        if len(matches) == 1 and _protected(path, matches[0]):
            candidates.add(path)
        elif len(matches) != 1 and (
            naming.is_signature_artifact(path.name)
            or bundle.is_signed_adoc(path)
            or bundle.has_pdf_signature_markers(path)
        ):
            raise SignedMoveError(f"Protected file has no unique applied record: {relative}")
    if not candidates:
        raise SignedMoveError("No protected indexed files found")
    explicit_companions: set[int] = set()
    for value in include or []:
        relative = _relative(value)
        path = _checked(root, relative)
        if scope not in relative.parents or path not in paths or len(indexed.get(relative, [])) != 1:
            raise SignedMoveError(f"Companion is outside the scope or not uniquely indexed: {relative}")
        record_id = indexed[relative][0].id
        if record_id is None:
            raise SignedMoveError(f"Companion has no record ID: {relative}")
        explicit_companions.add(record_id)
        candidates.add(path)
    remaining = list(candidates)
    expanded: set[Path] = set()
    while remaining:
        path = remaining.pop()
        if path in expanded:
            continue
        expanded.add(path)
        matches = indexed.get(path.relative_to(root), [])
        if len(matches) != 1:
            raise SignedMoveError(f"Bundle member has no unique applied record: {path.relative_to(root)}")
        partners: set[Path] = set()
        if path in detected:
            partners.update(detected[path].members)
        record = matches[0]
        if record.bundle_id:
            for member in records:
                if member.bundle_id != record.bundle_id:
                    continue
                if member.status != "applied" or not member.target_rel_path or not member.target_file_name:
                    raise SignedMoveError(f"Bundle is not completely applied: {record.bundle_id}")
                member_path = _checked(root, Path(member.target_rel_path) / member.target_file_name)
                if scope not in member_path.relative_to(root).parents:
                    raise SignedMoveError(f"Bundle extends outside review folder: {record.bundle_id}")
                partners.add(member_path)
        candidates.update(partners)
        remaining.extend(partners - expanded)

    entries = []
    for path in sorted(candidates):
        relative = path.relative_to(root)
        matches = indexed.get(relative, [])
        if len(matches) != 1 or not path.is_file():
            raise SignedMoveError(f"Bundle member is missing or ambiguous: {relative}")
        record = matches[0]
        digest = common.sha256_file(path)
        if record.id is None or digest != record.sha256:
            raise SignedMoveError(f"File does not match the index: {relative}")
        if Path(record.source_path).expanduser().resolve().is_relative_to(root):
            raise SignedMoveError(f"Refusing to move a source original: {relative}")
        entries.append({
            "record_id": record.id,
            "current_path": relative.as_posix(),
            "source_file_name": record.file_name,
            "sha256": digest,
            "suggested_folder": None,
            "case_id": None,
        })
    _write_private(report_path, {
        "version": 1, "folder": scope.as_posix(), "explicit_companions": sorted(explicit_companions),
        "entries": entries,
    })
    return len(entries)


def _rename_reviewed_folder(
    conn: sqlite3.Connection,
    root: Path,
    report_path: Path,
    scope: Path,
    destination_value: object,
    moves: dict[int, tuple[Path, Path, str | None, str | None]],
    records: list[db.FileRecord],
    *,
    execute: bool,
) -> tuple[int, list[str]]:
    """Rename one completely reviewed protected folder and update its index atomically."""
    destination_rel = _relative(destination_value)
    if destination_rel.parent != scope.parent or destination_rel == scope:
        raise SignedMoveError("A protected folder rename must use a different sibling folder")
    source_folder = _checked(root, scope)
    destination_folder = _checked(root, destination_rel)
    if not source_folder.is_dir() or destination_folder.exists():
        raise SignedMoveError("Protected folder source or destination is unsafe")
    if any(item.name.casefold() == destination_folder.name.casefold() for item in source_folder.parent.iterdir()):
        raise SignedMoveError("Protected folder destination collision")
    if not moves or any(source.parent != source_folder or dest.parent != destination_folder
                        for source, dest, _, _ in moves.values()):
        raise SignedMoveError("Every reviewed file must move with the protected folder")
    sources = {source for source, _, _, _ in moves.values()}
    children = list(source_folder.iterdir())
    if any(child.is_symlink() or not child.is_file() for child in children):
        raise SignedMoveError("Protected folder contains a symlink or nested directory")
    if set(children) - {source_folder / "README.md"} != sources:
        raise SignedMoveError("Protected folder contains files not included in the review")
    for record in records:
        if record.status in ("applied", "planned") and record.target_rel_path and record.id is not None:
            target = Path(record.target_rel_path)
            if (target == scope or scope in target.parents) and record.id not in moves:
                raise SignedMoveError(f"Protected folder has an unreviewed index record: {record.id}")
    pending = report_path.with_name(f"{report_path.stem}-pending.json")
    applied = report_path.with_name(f"{report_path.stem}-applied.json")
    if pending.exists() or pending.is_symlink() or applied.exists() or applied.is_symlink():
        raise SignedMoveError("Existing pending or applied journal requires review")
    if not execute:
        return len(moves), [destination_rel.as_posix()]
    journal = {
        "version": 1,
        "report": str(report_path),
        "folder_rename": {"current_path": scope.as_posix(), "applied_path": destination_rel.as_posix()},
        "moves": [
            {"record_id": record_id, "current_path": source.relative_to(root).as_posix(),
             "applied_path": dest.relative_to(root).as_posix(), "sha256": digest, "case_id": case}
            for record_id, (source, dest, digest, case) in moves.items()
        ],
    }
    _write_private(pending, journal)
    renamed = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        for record_id, (source, _, digest, _) in moves.items():
            record = db.get_by_id(conn, record_id)
            if (
                record is None or record.status != "applied" or record.sha256 != digest
                or Path(record.target_rel_path or "") / (record.target_file_name or "") != source.relative_to(root)
                or common.sha256_file(source) != digest
            ):
                raise SignedMoveError(f"File or index changed during folder rename: {source.relative_to(root)}")
        if set(source_folder.iterdir()) != set(children):
            raise SignedMoveError("Protected folder contents changed during review")
        _exclusive_move(source_folder, destination_folder)
        renamed = True
        _sync_directory(source_folder.parent)
        for record_id, (_, dest, digest, _) in moves.items():
            if common.sha256_file(dest) != digest:
                raise SignedMoveError(f"Moved file digest changed: {dest.relative_to(root)}")
            cursor = conn.execute(
                "UPDATE files SET target_rel_path = ?, classification_source = 'manual', confidence = 1.0 "
                "WHERE id = ? AND status = 'applied' AND target_rel_path = ?",
                (destination_rel.as_posix(), record_id, scope.as_posix()),
            )
            if cursor.rowcount != 1:
                raise SignedMoveError(f"Index changed during folder rename: {record_id}")
        db.record_folder_rename(conn, scope.as_posix(), destination_rel.as_posix())
    except (OSError, sqlite3.Error, SignedMoveError) as exc:
        errors: list[str] = []
        try:
            conn.rollback()
        except sqlite3.Error as rollback_error:
            errors.append(str(rollback_error))
        if renamed:
            try:
                _exclusive_move(destination_folder, source_folder)
                _sync_directory(source_folder.parent)
            except (OSError, SignedMoveError) as rollback_error:
                errors.append(str(rollback_error))
        detail = f"; rollback errors: {'; '.join(errors)}" if errors else "; changes rolled back"
        raise SignedMoveError(f"Folder rename failed{detail}; inspect journal {pending}") from exc
    try:
        conn.commit()
    except sqlite3.Error as exc:
        raise SignedMoveError(f"Index commit outcome is uncertain; recover journal {pending}") from exc
    try:
        _exclusive_move(pending, applied)
        _sync_directory(applied.parent)
    except (OSError, SignedMoveError) as exc:
        raise SignedMoveError(f"Folder rename committed; inspect journal {pending}") from exc
    return len(moves), [destination_rel.as_posix()]


def refresh_protection_flags(
    conn: sqlite3.Connection, config: dict, report_path: Path, *, execute: bool = False
) -> int:
    """Strengthen applied index flags from a verified protected-file inventory."""
    if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_mode & 0o777 != 0o600:
        raise SignedMoveError("Review report must be a private non-symlink file (0600)")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SignedMoveError(f"Cannot read review report: {exc}") from exc
    if not isinstance(report, dict) or report.get("version") != 1 or not isinstance(report.get("entries"), list):
        raise SignedMoveError("Invalid review report")
    root = common.get_vault_root(config)
    scope = _relative(report.get("folder"))
    records = list(db.iter_all(conn))
    by_id = {record.id: record for record in records}
    by_path: dict[Path, list[db.FileRecord]] = {}
    by_bundle: dict[str, set[int]] = {}
    for record in records:
        if record.status == "applied" and record.target_rel_path and record.target_file_name:
            by_path.setdefault(root / record.target_rel_path / record.target_file_name, []).append(record)
        if record.bundle_id and record.id is not None:
            by_bundle.setdefault(record.bundle_id, set()).add(record.id)
    selected: dict[int, Path] = {}
    for entry in report["entries"]:
        if not isinstance(entry, dict):
            raise SignedMoveError("Invalid review entry")
        record_id = entry.get("record_id")
        relative = _relative(entry.get("current_path"))
        path = _checked(root, relative)
        record = by_id.get(record_id)
        if (
            type(record_id) is not int or record_id in selected or scope not in relative.parents
            or record is None or record.status != "applied" or not path.is_file()
            or by_path.get(path) != [record] or record.sha256 != entry.get("sha256")
            or record.file_name != entry.get("source_file_name")
            or common.sha256_file(path) != record.sha256
        ):
            raise SignedMoveError(f"File or index changed since review: {relative}")
        selected[record_id] = path
    if not selected:
        raise SignedMoveError("Review report contains no entries")

    protected = {record_id for record_id, path in selected.items() if _protected(path, by_id[record_id])}
    for parent in {path.parent for path in selected.values()}:
        siblings = list(parent.iterdir())
        if any(path.is_symlink() for path in siblings):
            raise SignedMoveError(f"Symlink in source folder: {parent.relative_to(root)}")
        for path, info in bundle.detect_bundles(siblings).items():
            if path not in selected.values() or not info.is_signed_immutable:
                continue
            for member in info.members:
                matches = by_path.get(member, [])
                if len(matches) != 1 or matches[0].id not in selected:
                    raise SignedMoveError(f"Protected bundle member is not reviewed: {member.relative_to(root)}")
                protected.add(matches[0].id)
    for record_id in list(protected):
        record = by_id[record_id]
        if record.bundle_id:
            members = by_bundle[record.bundle_id]
            if not members.issubset(selected):
                raise SignedMoveError(f"Indexed bundle is not fully reviewed: {record.bundle_id}")
            protected.update(members)
    if protected != set(selected):
        raise SignedMoveError("Review includes a file without verified protection or bundle evidence")
    updates = [record_id for record_id in selected if not by_id[record_id].is_signed_immutable]
    if not execute or not updates:
        return len(updates)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for record_id in selected:
            current = db.get_by_id(conn, record_id)
            if current != by_id[record_id] or common.sha256_file(selected[record_id]) != current.sha256:
                raise SignedMoveError(f"File or index changed during protection update: {record_id}")
        for record_id in updates:
            cursor = conn.execute(
                "UPDATE files SET is_signed_immutable = 1 "
                "WHERE id = ? AND status = 'applied' AND is_signed_immutable = 0", (record_id,)
            )
            if cursor.rowcount != 1:
                raise SignedMoveError(f"Index changed during protection update: {record_id}")
        conn.commit()
    except (sqlite3.Error, OSError, SignedMoveError) as exc:
        try:
            conn.rollback()
        except sqlite3.Error as rollback_error:
            raise SignedMoveError(f"Protection update failed and rollback failed: {rollback_error}") from exc
        raise SignedMoveError(f"Protection update failed; inspect index before retrying: {exc}") from exc
    return len(updates)


def apply_review(
    conn: sqlite3.Connection, config: dict, report_path: Path, *, execute: bool = False
) -> tuple[int, list[str]]:
    """Validate or directly move and rename reviewed files, keeping protected extension chains.

    Args:
        conn: Open vault index.
        config: Loaded vault configuration.
        report_path: Reviewed private manifest.
        execute: Apply the move when true; otherwise only validate.

    Returns:
        Number of files and vault-relative folders to create or created.

    Raises:
        SignedMoveError: If validation or the move fails.
        OSError: If an input or journal cannot be read or written.
    """
    if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_mode & 0o777 != 0o600:
        raise SignedMoveError("Review report must be a private non-symlink file (0600)")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SignedMoveError(f"Cannot read review report: {exc}") from exc
    if not isinstance(report, dict) or report.get("version") != 1 or not isinstance(report.get("entries"), list):
        raise SignedMoveError("Invalid review report")
    root = common.get_vault_root(config)
    scope = _relative(report.get("folder"))
    records = list(db.iter_all(conn))
    by_id = {record.id: record for record in records}
    indexed: dict[str, list[int]] = {}
    by_bundle: dict[str, set[int]] = {}
    for record in records:
        if (
            record.status in ("applied", "planned") and record.id is not None
            and record.target_rel_path and record.target_file_name
        ):
            key = (Path(record.target_rel_path) / record.target_file_name).as_posix().casefold()
            indexed.setdefault(key, []).append(record.id)
        if record.bundle_id and record.id is not None:
            by_bundle.setdefault(record.bundle_id, set()).add(record.id)
    entries: dict[int, tuple[Path, Path, str | None, str | None]] = {}
    cases: dict[str, set[Path]] = {}
    destinations: set[str] = set()
    for entry in report["entries"]:
        if not isinstance(entry, dict):
            raise SignedMoveError("Invalid review entry")
        record_id = entry.get("record_id")
        if type(record_id) is not int or record_id in entries:
            raise SignedMoveError("Invalid or duplicate record ID")
        relative = _relative(entry.get("current_path"))
        if scope not in relative.parents:
            raise SignedMoveError(f"File is outside the review scope: {relative}")
        source = _checked(root, relative)
        record = by_id.get(record_id)
        digest = entry.get("sha256")
        if (
            record is None or record.status != "applied" or not source.is_file()
            or Path(record.target_rel_path or "") / (record.target_file_name or "") != relative
            or record.sha256 != digest or not isinstance(digest, str)
            or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            or common.sha256_file(source) != digest
            or Path(record.source_path).expanduser().resolve().is_relative_to(root)
            or record.file_name != entry.get("source_file_name")
            or indexed.get(relative.as_posix().casefold()) != [record_id]
        ):
            raise SignedMoveError(f"File or index changed since review: {relative}")
        folder_value = entry.get("suggested_folder")
        case = entry.get("case_id")
        new_name = _suggested_name(entry.get("suggested_file_name"), source)
        if folder_value is None:
            if case is not None and new_name == source.name:
                raise SignedMoveError(f"Case without a destination: {relative}")
            destination = source.with_name(new_name)
        else:
            folder = _relative(folder_value)
            if not isinstance(case, str) or re.fullmatch(r"[A-Za-z0-9_-]+", case) is None:
                raise SignedMoveError(f"A moved file needs a case ID: {relative}")
            destination = _checked(root, folder / new_name)
            if destination == source:
                raise SignedMoveError(f"Destination is unchanged: {relative}")
        if case is not None and (not isinstance(case, str) or re.fullmatch(r"[A-Za-z0-9_-]+", case) is None):
            raise SignedMoveError(f"Invalid case ID: {relative}")
        if destination != source:
            key = str(destination.relative_to(root)).casefold()
            parent = destination.parent
            for ancestor in (parent, *parent.parents):
                if ancestor == root:
                    break
                if ancestor.exists() and not ancestor.is_dir():
                    raise SignedMoveError(f"Destination parent is not a directory: {ancestor.relative_to(root)}")
            collision = parent.is_dir() and any(
                child.name.casefold() == destination.name.casefold() for child in parent.iterdir()
            )
            if key in destinations or key in indexed or destination.exists() or collision:
                raise SignedMoveError(f"Destination collision: {destination.relative_to(root)}")
            destinations.add(key)
            if case is not None:
                cases.setdefault(case, set()).add(destination.parent)
        entries[record_id] = (source, destination, digest, case)
    if not entries:
        raise SignedMoveError("Review report contains no entries")
    if any(len(folders) != 1 for folders in cases.values()):
        raise SignedMoveError("A case cannot be split between destination folders")

    moves = {record_id: item for record_id, item in entries.items() if item[0] != item[1]}
    explicit_companions = report.get("explicit_companions", [])
    if (
        not isinstance(explicit_companions, list)
        or any(type(member) is not int for member in explicit_companions)
        or len(set(explicit_companions)) != len(explicit_companions)
        or not set(explicit_companions).issubset(entries)
    ):
        raise SignedMoveError("Invalid explicit companion membership")
    required_cases = report.get("required_cases", {})
    if not isinstance(required_cases, dict):
        raise SignedMoveError("Invalid required case membership")
    for case, members in required_cases.items():
        if (
            not isinstance(case, str) or re.fullmatch(r"[A-Za-z0-9_-]+", case) is None
            or not isinstance(members, list) or not members
            or any(type(member) is not int for member in members)
            or len(set(members)) != len(members)
        ):
            raise SignedMoveError("Invalid required case membership")
        if not set(members).issubset(entries):
            raise SignedMoveError(f"Required case member is missing: {case}")
        if any(member in moves for member in members) and any(
            member not in moves or moves[member][3] != case for member in members
        ):
            raise SignedMoveError(f"Required case must move completely: {case}")
    protected_cases = {
        (case, source.parent)
        for record_id, (source, _, _, case) in moves.items()
        if _protected(source, by_id[record_id])
    }
    detected_by_parent: dict[Path, dict[Path, bundle.BundleInfo]] = {}
    for record_id, (source, destination, _, case) in moves.items():
        record = by_id[record_id]
        if source.parent not in detected_by_parent:
            siblings = list(source.parent.iterdir())
            if any(sibling.is_symlink() for sibling in siblings):
                raise SignedMoveError(f"Symlink in source folder: {source.parent.relative_to(root)}")
            detected_by_parent[source.parent] = bundle.detect_bundles(siblings)
        sibling_group = detected_by_parent[source.parent].get(source)
        if not _protected(source, record):
            partner_ids = by_bundle.get(record.bundle_id, set()) if record.bundle_id else set()
            if sibling_group:
                partner_ids = partner_ids | {
                    other_id for other_id, (other_source, _, _, _) in moves.items()
                    if other_source in sibling_group.members
                }
            linked = any(
                other_id != record_id and other_id in moves and moves[other_id][3] == case
                and (
                    _protected(moves[other_id][0], by_id[other_id])
                    or (
                        other_id in explicit_companions
                        and (case, moves[other_id][0].parent) in protected_cases
                    )
                )
                for other_id in partner_ids
            )
            explicit = record_id in explicit_companions and (case, source.parent) in protected_cases
            if not explicit and not linked:
                raise SignedMoveError(f"Companion has no protected case member: {source.relative_to(root)}")
        if record.bundle_id:
            ids = by_bundle[record.bundle_id]
            if not ids.issubset(moves) or any(moves[other][1].parent != destination.parent for other in ids):
                raise SignedMoveError(f"Bundle must move completely to one folder: {record.bundle_id}")
        if sibling_group and any(
            not any(other_source == partner and other_dest.parent == destination.parent
                    for other_source, other_dest, _, _ in moves.values())
            for partner in sibling_group.members
        ):
            raise SignedMoveError(f"Detected bundle must move completely: {source.relative_to(root)}")
        group = set(by_bundle.get(record.bundle_id, set())) if record.bundle_id else set()
        if sibling_group:
            group |= {
                other_id for other_id, (other_source, _, _, _) in moves.items()
                if other_source in sibling_group.members
            }
        for other_id in group & moves.keys():
            other_source, other_destination = moves[other_id][0], moves[other_id][1]
            same_base = _base_name(other_source.name) == _base_name(source.name)
            if same_base and _base_name(other_destination.name) != _base_name(destination.name):
                raise SignedMoveError(f"Bundle members must share their renamed base name: {source.relative_to(root)}")

    if "rename_folder_to" in report:
        if any(source.name != destination.name for source, destination, _, _ in moves.values()):
            raise SignedMoveError("Rename files and folders in separate signed reviews")
        if len(moves) != len(entries):
            raise SignedMoveError("Every entry must move in a protected folder rename")
        return _rename_reviewed_folder(
            conn, root, report_path, scope, report["rename_folder_to"], moves, records, execute=execute
        )

    folders = sorted({
        folder for _, destination, _, _ in moves.values()
        for folder in (destination.parent, *destination.parent.parents)
        if folder != root and folder.is_relative_to(root) and not folder.exists()
    }, key=lambda path: (len(path.parts), str(path)))
    folder_names = [folder.relative_to(root).as_posix() for folder in folders]
    pending = report_path.with_name(f"{report_path.stem}-pending.json")
    applied = report_path.with_name(f"{report_path.stem}-applied.json")
    if moves and (pending.exists() or pending.is_symlink() or applied.exists() or applied.is_symlink()):
        raise SignedMoveError("Existing pending or applied journal requires review")
    if not execute or not moves:
        return len(moves), folder_names

    journal = {
        "version": 1,
        "report": str(report_path),
        "moves": [
            {"record_id": record_id, "current_path": source.relative_to(root).as_posix(),
             "applied_path": destination.relative_to(root).as_posix(), "sha256": digest, "case_id": case}
            for record_id, (source, destination, digest, case) in moves.items()
        ],
    }
    _write_private(pending, journal)
    completed: list[tuple[Path, Path]] = []
    created: list[Path] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        for record_id, (source, destination, digest, _) in moves.items():
            record = db.get_by_id(conn, record_id)
            if (
                record != by_id[record_id] or common.sha256_file(source) != digest
                or _checked(root, destination.relative_to(root)) != destination
            ):
                raise SignedMoveError(f"File or index changed during apply: {source.relative_to(root)}")
        for folder in folders:
            _checked(root, folder.relative_to(root)).mkdir()
            created.append(folder)
            _sync_directory(folder.parent)
        for record_id, (source, destination, digest, _) in moves.items():
            _checked(root, source.relative_to(root))
            _checked(root, destination.relative_to(root))
            _exclusive_move(source, destination)
            completed.append((source, destination))
            _sync_directory(source.parent)
            _sync_directory(destination.parent)
            if common.sha256_file(destination) != digest:
                raise SignedMoveError(f"Moved file digest changed: {destination.relative_to(root)}")
            cursor = conn.execute(
                "UPDATE files SET target_rel_path = ?, target_file_name = ?, "
                "classification_source = 'manual', confidence = 1.0 "
                "WHERE id = ? AND status = 'applied' AND target_rel_path = ? AND target_file_name = ?",
                (
                    str(destination.parent.relative_to(root)), destination.name, record_id,
                    str(source.parent.relative_to(root)), source.name,
                ),
            )
            if cursor.rowcount != 1:
                raise SignedMoveError(f"Index changed during apply: {source.relative_to(root)}")
    except (OSError, sqlite3.Error, SignedMoveError) as exc:
        errors: list[str] = []
        try:
            conn.rollback()
        except sqlite3.Error as rollback_error:
            errors.append(str(rollback_error))
        for source, destination in reversed(completed):
            try:
                _exclusive_move(destination, source)
                _sync_directory(source.parent)
                _sync_directory(destination.parent)
            except (OSError, SignedMoveError) as rollback_error:
                errors.append(str(rollback_error))
        for folder in reversed(created):
            try:
                folder.rmdir()
                _sync_directory(folder.parent)
            except OSError as rollback_error:
                errors.append(str(rollback_error))
        detail = f"; rollback errors: {'; '.join(errors)}" if errors else "; changes rolled back"
        raise SignedMoveError(f"Move failed{detail}; inspect journal {pending}") from exc
    try:
        conn.commit()
    except sqlite3.Error as exc:
        rollback_detail = ""
        try:
            conn.rollback()
        except sqlite3.Error as rollback_error:
            rollback_detail = f"; rollback failed: {rollback_error}"
        raise SignedMoveError(
            f"Index commit outcome is uncertain; inspect or recover journal {pending}{rollback_detail}"
        ) from exc
    try:
        _exclusive_move(pending, applied)
        _sync_directory(applied.parent)
    except (OSError, SignedMoveError) as exc:
        raise SignedMoveError(
            f"Moves committed, but journal finalization failed; inspect {pending} and {applied}"
        ) from exc
    return len(moves), folder_names


def move_folder_record(
    conn: sqlite3.Connection,
    config: dict,
    record_id: int,
    destination_folder: str,
    *,
    new_name: str | None = None,
    execute: bool = False,
) -> tuple[str, str, list[str]]:
    """Validate or move one indexed directory record (DICOM set, unpacked `.asice`) as a whole.

    The directory is renamed atomically without overwriting; its size must still match the index.

    Args:
        conn: Open vault index.
        config: Loaded vault configuration.
        record_id: ID of an applied record that points at a vault directory.
        destination_folder: Vault-relative parent folder for the directory.
        new_name: Optional new directory name; keeps the current name when omitted.
        execute: Apply the move when true; otherwise only validate.

    Returns:
        Current and new vault-relative paths and the folders to create or created.

    Raises:
        SignedMoveError: If the record, directory, or destination is unsafe.
        OSError: If the move or journal write fails.
    """
    root = common.get_vault_root(config)
    record = db.get_by_id(conn, record_id)
    if record is None or record.status != "applied" or not record.target_rel_path or not record.target_file_name:
        raise SignedMoveError("Record is not an applied vault copy")
    relative = Path(record.target_rel_path) / record.target_file_name
    source = _checked(root, _relative(relative.as_posix()))
    if not source.is_dir():
        raise SignedMoveError(f"Record does not point at a directory: {relative}")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise SignedMoveError(f"Symlink inside directory record: {path.relative_to(root)}")
    if common.dir_size(source) != record.size_bytes:
        raise SignedMoveError(f"Directory size does not match the index: {relative}")
    name = new_name or source.name
    if "/" in name or name in (".", ".."):
        raise SignedMoveError("Invalid directory name")
    destination = _checked(root, _relative(destination_folder) / name)
    if destination == source or source in destination.parents:
        raise SignedMoveError("Destination must be outside the directory itself")
    parent = destination.parent
    for ancestor in (parent, *parent.parents):
        if ancestor == root:
            break
        if ancestor.exists() and not ancestor.is_dir():
            raise SignedMoveError(f"Destination parent is not a directory: {ancestor.relative_to(root)}")
    if destination.exists() or (parent.is_dir() and any(
        child.name.casefold() == name.casefold() for child in parent.iterdir()
    )):
        raise SignedMoveError(f"Destination collision: {destination.relative_to(root)}")
    folders = sorted(
        (folder for folder in (parent, *parent.parents) if folder != root and folder.is_relative_to(root)
         and not folder.exists()),
        key=lambda path: len(path.parts),
    )
    folder_names = [folder.relative_to(root).as_posix() for folder in folders]
    new_relative = destination.relative_to(root).as_posix()
    if not execute:
        return relative.as_posix(), new_relative, folder_names

    created: list[Path] = []
    moved = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        for folder in folders:
            folder.mkdir()
            created.append(folder)
            _sync_directory(folder.parent)
        _exclusive_move(source, destination)
        moved = True
        _sync_directory(source.parent)
        _sync_directory(destination.parent)
        cursor = conn.execute(
            "UPDATE files SET target_rel_path = ?, target_file_name = ?, "
            "classification_source = 'manual', confidence = 1.0 "
            "WHERE id = ? AND status = 'applied' AND target_rel_path = ? AND target_file_name = ?",
            (str(parent.relative_to(root)), name, record_id, record.target_rel_path, record.target_file_name),
        )
        if cursor.rowcount != 1:
            raise SignedMoveError(f"Index changed during apply: {relative}")
        conn.commit()
    except (OSError, sqlite3.Error, SignedMoveError) as exc:
        errors: list[str] = []
        try:
            conn.rollback()
        except sqlite3.Error as rollback_error:
            errors.append(str(rollback_error))
        if moved:
            try:
                _exclusive_move(destination, source)
            except (OSError, SignedMoveError) as rollback_error:
                errors.append(str(rollback_error))
        for folder in reversed(created):
            try:
                folder.rmdir()
            except OSError as rollback_error:
                errors.append(str(rollback_error))
        detail = f"; rollback errors: {'; '.join(errors)}" if errors else "; changes rolled back"
        raise SignedMoveError(f"Directory move failed{detail}") from exc
    _write_private(
        common.report_path("reviews", f"folder-move-{record_id}-{datetime.now():%Y%m%d-%H%M%S}-applied.json"),
        {"version": 1, "record_id": record_id, "current_path": relative.as_posix(),
         "applied_path": new_relative, "size_bytes": record.size_bytes},
    )
    return relative.as_posix(), new_relative, folder_names


def recover_pending(
    conn: sqlite3.Connection, config: dict, journal_path: Path, *, execute: bool = False
) -> tuple[str, int]:
    """Reconcile an interrupted move from its private journal without overwriting files.

    Args:
        conn: Open vault index.
        config: Loaded vault configuration.
        journal_path: Private pending journal from the interrupted move.
        execute: Recover or finalize when true; otherwise only validate.

    Returns:
        Index state (`before` or `after`) and the number of journaled file moves.

    Raises:
        SignedMoveError: If the journal, files, or recovery state is unsafe.
        OSError: If files cannot be read.
    """
    if (
        not journal_path.name.endswith("-pending.json") or journal_path.is_symlink()
        or not journal_path.is_file() or journal_path.stat().st_mode & 0o777 != 0o600
    ):
        raise SignedMoveError("Recovery requires a private pending journal (0600)")
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SignedMoveError(f"Cannot read pending journal: {exc}") from exc
    if not isinstance(journal, dict) or journal.get("version") != 1 or not isinstance(journal.get("moves"), list):
        raise SignedMoveError("Invalid pending journal")
    root = common.get_vault_root(config)
    rename_spec = journal.get("folder_rename")
    rename_paths: tuple[Path, Path] | None = None
    if rename_spec is not None:
        if not isinstance(rename_spec, dict):
            raise SignedMoveError("Invalid folder rename journal")
        old_folder = _relative(rename_spec.get("current_path"))
        new_folder = _relative(rename_spec.get("applied_path"))
        if old_folder.parent != new_folder.parent or old_folder == new_folder:
            raise SignedMoveError("Invalid folder rename journal paths")
        rename_paths = (_checked(root, old_folder), _checked(root, new_folder))

    def validate() -> tuple[str, list[tuple[Path, Path]]]:
        """Check index state and verify that each journaled file exists exactly once."""
        states: set[str] = set()
        to_restore: list[tuple[Path, Path]] = []
        seen_ids: set[int] = set()
        seen_paths: set[str] = set()
        if not journal["moves"]:
            raise SignedMoveError("Pending journal has no moves")
        for item in journal["moves"]:
            if not isinstance(item, dict):
                raise SignedMoveError("Invalid pending journal entry")
            record_id = item.get("record_id")
            if type(record_id) is not int or record_id in seen_ids:
                raise SignedMoveError("Invalid or duplicate journal record")
            seen_ids.add(record_id)
            source_rel = _relative(item.get("current_path"))
            dest_rel = _relative(item.get("applied_path"))
            if (
                not dest_rel.name.casefold().endswith(_protected_suffix(source_rel.name).casefold())
                or source_rel == dest_rel
            ):
                raise SignedMoveError("Journal would change a protected extension or has identical paths")
            for path in (source_rel, dest_rel):
                key = path.as_posix().casefold()
                if key in seen_paths:
                    raise SignedMoveError(f"Duplicate journal path: {path}")
                seen_paths.add(key)
            source = _checked(root, source_rel)
            destination = _checked(root, dest_rel)
            if rename_paths and (source.parent, destination.parent) != rename_paths:
                raise SignedMoveError("Journal file paths disagree with folder rename")
            digest = item.get("sha256")
            record = db.get_by_id(conn, record_id)
            if (
                not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None
                or record is None or record.status != "applied" or record.sha256 != digest
                or Path(record.source_path).expanduser().resolve().is_relative_to(root)
            ):
                raise SignedMoveError(f"Journal does not match the index: {record_id}")
            indexed = Path(record.target_rel_path or "") / (record.target_file_name or "")
            if indexed == source_rel:
                states.add("before")
            elif indexed == dest_rel:
                states.add("after")
            else:
                raise SignedMoveError(f"Journal destination does not match the index: {record_id}")
            if source.is_file() == destination.is_file():
                raise SignedMoveError(f"Expected exactly one copy at journal paths: {record_id}")
            current = source if source.is_file() else destination
            if common.sha256_file(current) != digest:
                raise SignedMoveError(f"Journal file digest does not match: {record_id}")
            if current == destination:
                to_restore.append((destination, source))
        if len(states) != 1:
            raise SignedMoveError("Index contains a mixture of pre-move and post-move paths")
        state = states.pop()
        if state == "after" and len(to_restore) != len(journal["moves"]):
            raise SignedMoveError("Committed index does not match the file locations")
        if rename_paths:
            source_folder, destination_folder = rename_paths
            if (
                source_folder.is_dir() == destination_folder.is_dir()
                or len(to_restore) not in (0, len(journal["moves"]))
                or (bool(to_restore) != destination_folder.is_dir())
            ):
                raise SignedMoveError("Folder rename journal has an ambiguous filesystem state")
        return state, to_restore

    state, moves = validate()
    suffix = "-recovered.json" if state == "before" else "-applied.json"
    result = journal_path.with_name(journal_path.name.removesuffix("-pending.json") + suffix)
    if result.exists() or result.is_symlink():
        raise SignedMoveError(f"Recovery result already exists: {result}")
    if not execute:
        return state, len(moves)
    try:
        conn.execute("BEGIN IMMEDIATE")
        checked_state, checked_moves = validate()
        if (checked_state, checked_moves) != (state, moves):
            raise SignedMoveError("Journal state changed during recovery")
        if state == "before":
            if rename_paths and moves:
                _exclusive_move(rename_paths[1], rename_paths[0])
                _sync_directory(rename_paths[0].parent)
            else:
                for source, destination in moves:
                    _exclusive_move(source, destination)
                    _sync_directory(source.parent)
                    _sync_directory(destination.parent)
        conn.commit()
        _exclusive_move(journal_path, result)
        _sync_directory(result.parent)
    except (OSError, sqlite3.Error, SignedMoveError) as exc:
        conn.rollback()
        raise SignedMoveError(
            f"Recovery interrupted; inspect {journal_path} and {result} before retrying"
        ) from exc
    return state, len(moves)
