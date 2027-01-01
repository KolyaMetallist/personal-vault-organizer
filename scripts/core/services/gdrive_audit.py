"""Read-only audit of a legacy Google Drive account via the `rclone` CLI."""

from __future__ import annotations

import csv
import html
import json
import logging
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from scripts.core.infra import common, db, fs_safe

logger = logging.getLogger(__name__)

_GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
_GOOGLE_EXPORT_FORMATS: dict[str, str] = {
    "application/vnd.google-apps.document": "docx",
    "application/vnd.google-apps.spreadsheet": "xlsx",
    "application/vnd.google-apps.presentation": "pdf",
}
_REPORT_HEADER = ("bucket", "drive_path", "name", "mime_type", "md5", "modified_time", "local_match_path")
_BUCKETS = (
    ("EXACT_DUP_LOCAL", "exact_dup_local"),
    ("BINARY_UNIQUE_IN_DRIVE", "binary_unique_in_drive"),
    ("GOOGLE_NATIVE_UNIQUE", "google_native_unique"),
    ("NAME_COLLISION_DIFF_HASH", "name_collision_diff_hash"),
)


class GdriveAuditError(Exception):
    """Raised when `rclone` is missing, exits non-zero, or returns unparseable output."""


@dataclass
class ClassifiedEntries:
    """Drive entries classified into the four gdrive-audit buckets."""

    exact_dup_local: list[dict] = field(default_factory=list)
    binary_unique_in_drive: list[dict] = field(default_factory=list)
    google_native_unique: list[dict] = field(default_factory=list)
    name_collision_diff_hash: list[dict] = field(default_factory=list)


@dataclass
class GdriveAuditResult:
    """Summary counts and report paths returned by `run_gdrive_audit`."""

    exact_dup_local: int
    binary_unique_in_drive: int
    google_native_unique: int
    name_collision_diff_hash: int
    report_csv_path: Path
    report_html_path: Path
    warnings: list[str] = field(default_factory=list)


def _looks_shared_with_me(entry: dict) -> bool:
    """Best-effort check for whether `entry` is flagged as shared."""
    return bool(entry.get("Shared"))


def list_drive_entries(
    remote_name: str, include_shared: bool = False, rclone_args: Sequence[str] = ()
) -> list[dict]:
    """List every file and folder in a configured rclone Google Drive remote.

    Args:
        remote_name: Configured rclone Drive remote name.
        include_shared: When False, skip entries flagged `Shared`.
        rclone_args: Extra global rclone flags.

    Returns:
        Parsed JSON entries from `rclone lsjson`.

    Raises:
        GdriveAuditError: If rclone is missing, fails, or emits invalid JSON.
    """
    if shutil.which("rclone") is None:
        raise GdriveAuditError(
            "The 'rclone' command was not found on PATH. Install rclone and configure a "
            "'drive' remote with `rclone config` before running gdrive-audit."
        )
    command = ["rclone", "lsjson", "--hash", "-R", f"{remote_name}:", *rclone_args]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise GdriveAuditError(f"Could not run rclone: {exc}") from exc
    if result.returncode != 0:
        raise GdriveAuditError(
            f"rclone exited with status {result.returncode} listing remote '{remote_name}': {result.stderr.strip()}"
        )
    try:
        entries = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GdriveAuditError(f"rclone produced output that is not valid JSON: {exc}") from exc
    if not isinstance(entries, list):
        raise GdriveAuditError("rclone lsjson output was valid JSON but not a list of entries.")
    if include_shared:
        return entries
    return [entry for entry in entries if not _looks_shared_with_me(entry)]


def classify_drive_entries(conn: sqlite3.Connection, drive_entries: list[dict]) -> ClassifiedEntries:
    """Classify Google Drive entries into the four gdrive-audit buckets.

    Args:
        conn: Open connection to the vault database.
        drive_entries: Entries as returned by `list_drive_entries`.

    Returns:
        The four buckets of classified entries.
    """
    classified = ClassifiedEntries()
    for entry in drive_entries:
        if entry.get("IsDir"):
            continue
        mime_type = entry.get("MimeType") or ""
        if mime_type.startswith(_GOOGLE_NATIVE_PREFIX):
            classified.google_native_unique.append(entry)
            continue
        md5 = (entry.get("Hashes") or {}).get("md5")
        if md5 and db.find_by_md5(conn, md5):
            classified.exact_dup_local.append(entry)
            continue
        if db.find_by_filename(conn, entry.get("Name", "")):
            classified.name_collision_diff_hash.append(entry)
            continue
        classified.binary_unique_in_drive.append(entry)
    return classified


def _entry_to_row(bucket: str, entry: dict) -> tuple[str, str, str, str, str, str, str]:
    """Build one `gdrive_audit.csv` row."""
    md5 = (entry.get("Hashes") or {}).get("md5") or ""
    return (
        bucket,
        str(entry.get("Path", "")),
        str(entry.get("Name", "")),
        str(entry.get("MimeType", "")),
        md5,
        str(entry.get("ModTime", "")),
        "",
    )


def _render_bucket_section(bucket_name: str, entries: list[dict]) -> str:
    """Render one HTML table section for a single bucket."""
    heading = f"<h2>{html.escape(bucket_name)} ({len(entries)})</h2>\n"
    if not entries:
        return heading + "<p>No entries.</p>\n"
    rows = []
    for entry in entries:
        md5 = (entry.get("Hashes") or {}).get("md5") or ""
        cells = (
            str(entry.get("Path", "")),
            str(entry.get("Name", "")),
            str(entry.get("MimeType", "")),
            md5,
            str(entry.get("ModTime", "")),
        )
        rows.append("<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in cells) + "</tr>")
    table = (
        "<table>\n<thead><tr><th>Drive path</th><th>Name</th><th>MIME type</th>"
        "<th>MD5</th><th>Modified</th></tr></thead>\n<tbody>\n"
        + "\n".join(rows)
        + "\n</tbody>\n</table>\n"
    )
    return heading + table


def _render_html_report(classified: ClassifiedEntries) -> str:
    """Render the self-contained `gdrive_audit.html` report."""
    summary = "".join(
        f"<li><strong>{html.escape(bucket_name)}</strong>: {len(getattr(classified, attr))}</li>"
        for bucket_name, attr in _BUCKETS
    )
    sections = "".join(_render_bucket_section(bucket_name, getattr(classified, attr)) for bucket_name, attr in _BUCKETS)
    style = (
        "body { font-family: -apple-system, Helvetica, Arial, sans-serif; margin: 2rem; color: #1a1a1a; }\n"
        "h1 { font-size: 1.4rem; }\n"
        "h2 { font-size: 1.1rem; margin-top: 2rem; border-bottom: 1px solid #ccc; padding-bottom: 0.25rem; }\n"
        "table { border-collapse: collapse; width: 100%; margin-top: 0.5rem; }\n"
        "th, td { border: 1px solid #ddd; padding: 0.35rem 0.5rem; font-size: 0.85rem; text-align: left; "
        "word-break: break-all; }\n"
        "th { background: #f2f2f2; }\n"
        "tr:nth-child(even) { background: #fafafa; }\n"
        "ul.summary { line-height: 1.6; }\n"
    )
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        "<title>Google Drive legacy audit</title>\n"
        f"<style>\n{style}</style>\n</head>\n<body>\n"
        "<h1>Google Drive legacy audit</h1>\n"
        f'<ul class="summary">{summary}</ul>\n'
        f"{sections}"
        "</body>\n</html>\n"
    )


def write_gdrive_audit_reports(classified: ClassifiedEntries, _config: common.VaultConfigInput) -> tuple[Path, Path]:
    """Write the CSV and HTML gdrive-audit reports under `reports/audit/`.

    Args:
        classified: Buckets produced by `classify_drive_entries`.
        _config: Loaded configuration (unused).

    Returns:
        `(report_csv_path, report_html_path)`.
    """
    csv_path = common.report_path("audit", "gdrive_audit.csv")
    html_path = common.report_path("audit", "gdrive_audit.html")
    common.ensure_parent_dir(csv_path)
    common.ensure_parent_dir(html_path)

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(_REPORT_HEADER)
        for bucket_name, attr in _BUCKETS:
            for entry in getattr(classified, attr):
                writer.writerow(_entry_to_row(bucket_name, entry))

    html_path.write_text(_render_html_report(classified), encoding="utf-8")
    return csv_path, html_path


def _entry_size(entry: dict) -> int:
    """Return a non-negative byte-size estimate for one Drive entry."""
    size = entry.get("Size")
    return size if isinstance(size, int) and size >= 0 else 0


def _prepare_download(destination: Path) -> None:
    """Check the output path and create missing staging directories without following links."""
    with suppress(FileNotFoundError):
        fs_safe.stat_regular_file_no_symlink(destination)
    fs_safe.ensure_directory_no_symlink(destination.parent)


def _run_rclone_copy(args: list[str]) -> None:
    """Run an `rclone` transfer and raise if it fails."""
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise GdriveAuditError(f"rclone copy failed: {result.stderr.strip()}")


def _record_warning(message: str, warnings: list[str] | None) -> None:
    """Append a warning to `warnings` when provided, and log it."""
    if warnings is not None:
        warnings.append(message)
    logger.warning(message)


def _copy_binary_entry(
    entry: dict,
    remote_name: str,
    staging_root: Path,
    rclone_args: Sequence[str] = (),
    warnings: list[str] | None = None,
) -> bool:
    """Copy one binary Drive file into the staging folder."""
    drive_path = entry.get("Path") or entry.get("Name")
    try:
        relative = fs_safe.validate_relative_path(drive_path, label="Drive listing Path")
        destination = staging_root / relative
        _prepare_download(destination)
        _run_rclone_copy(["rclone", "copyto", f"{remote_name}:{relative.as_posix()}", str(destination), *rclone_args])
    except (GdriveAuditError, fs_safe.UnsafePathError, OSError) as exc:
        _record_warning(f"gdrive-audit: skipping {drive_path!r}: {exc}", warnings)
        return False
    return True


def _stamp_drive_mod_time(exported: Path, mod_time: str) -> None:
    """Give an exported Google Doc/Sheet/Slide the document's Drive modification date."""
    if not mod_time:
        return
    try:
        when = datetime.fromisoformat(mod_time.replace("Z", "+00:00"))
    except ValueError:
        return
    common.set_file_times(exported, when)


def _export_native_entry(
    entry: dict,
    remote_name: str,
    staging_root: Path,
    rclone_args: Sequence[str] = (),
    warnings: list[str] | None = None,
) -> bool:
    """Export one native Google Doc/Sheet/Slide and write its sidecar JSON."""
    export_ext = _GOOGLE_EXPORT_FORMATS.get(entry.get("MimeType", ""))
    if export_ext is None:
        return False
    drive_path = entry.get("Path") or entry.get("Name")
    try:
        name = fs_safe.validate_name_component(entry.get("Name"), label="Drive listing Name")
        relative = fs_safe.validate_relative_path(drive_path, label="Drive listing Path")
        exported = staging_root / relative.parent / f"{name}.{export_ext}"
        sidecar_path = exported.with_suffix(f".{export_ext}.json")
        with suppress(FileNotFoundError):
            fs_safe.stat_regular_file_no_symlink(sidecar_path)
        _prepare_download(exported)
        _run_rclone_copy(
            [
                "rclone",
                "copyto",
                f"--drive-export-formats={export_ext}",
                f"{remote_name}:{relative.as_posix()}",
                str(exported),
                *rclone_args,
            ]
        )
        fs_safe.stat_regular_file_no_symlink(exported)
        mod_time = entry.get("ModTime", "")
        _stamp_drive_mod_time(exported, mod_time)
        drive_id = entry.get("ID", "")
        sidecar = {
            "id": drive_id,
            "name": name,
            "webViewLink": f"https://drive.google.com/open?id={drive_id}",
            "modifiedTime": mod_time,
        }
        fs_safe.write_text_atomic(sidecar_path, json.dumps(sidecar, indent=2) + "\n")
    except (GdriveAuditError, fs_safe.UnsafePathError, OSError) as exc:
        _record_warning(f"gdrive-audit: skipping export of {drive_path!r}: {exc}", warnings)
        return False
    return True


def download_unique_files(
    classified: ClassifiedEntries,
    remote_name: str,
    config: common.VaultConfigInput,
    warnings: list[str] | None = None,
) -> int:
    """Download unique binary files and export native Google docs to staging.

    Args:
        classified: Buckets produced by `classify_drive_entries`.
        remote_name: Name of the configured rclone Drive remote.
        config: Loaded configuration.
        warnings: Optional list receiving human-readable skip messages.

    Returns:
        Total count of files successfully downloaded or exported.
    """
    staging_root = common.get_vault_root(config) / "00_Inbox_Staging" / "from_gdrive_legacy"
    rclone_args = common.rclone_password_args(config)
    downloaded = 0
    for entry in classified.binary_unique_in_drive:
        if _copy_binary_entry(entry, remote_name, staging_root, rclone_args, warnings=warnings):
            downloaded += 1
    for entry in classified.google_native_unique:
        if _export_native_entry(entry, remote_name, staging_root, rclone_args, warnings=warnings):
            downloaded += 1
    return downloaded


def run_gdrive_audit(
    conn: sqlite3.Connection,
    config: common.VaultConfigInput,
    include_shared: bool = False,
    download_unique: bool = False,
) -> GdriveAuditResult:
    """Run the full read-only Google Drive audit and write its reports.

    Args:
        conn: Open connection to the vault database.
        config: Loaded configuration.
        include_shared: Forwarded to `list_drive_entries`.
        download_unique: Download unique Drive items after checking free space.

    Returns:
        Counts per bucket and paths of generated reports.

    Raises:
        GdriveAuditError: If `rclone_remote` is missing or `rclone` fails.
        InsufficientDiskSpaceError: If free disk space is insufficient for downloads.
    """
    remote_name = (common.ensure_config_dict(config).get("gdrive_legacy") or {}).get("rclone_remote")
    if not remote_name:
        raise GdriveAuditError(
            "config.local.yaml is missing 'gdrive_legacy.rclone_remote'. Add it under the "
            "'gdrive_legacy' section (see config/config.local.example.yaml)."
        )

    entries = list_drive_entries(
        remote_name, include_shared=include_shared, rclone_args=common.rclone_password_args(config)
    )
    classified = classify_drive_entries(conn, entries)
    csv_path, html_path = write_gdrive_audit_reports(classified, config)

    warnings: list[str] = []
    if download_unique:
        estimated_bytes = sum(_entry_size(e) for e in classified.binary_unique_in_drive)
        estimated_bytes += sum(_entry_size(e) for e in classified.google_native_unique)
        common.disk_space_guard(common.get_vault_root(config), estimated_bytes, label="gdrive-audit --download-unique")
        download_unique_files(classified, remote_name, config, warnings=warnings)

    return GdriveAuditResult(
        exact_dup_local=len(classified.exact_dup_local),
        binary_unique_in_drive=len(classified.binary_unique_in_drive),
        google_native_unique=len(classified.google_native_unique),
        name_collision_diff_hash=len(classified.name_collision_diff_hash),
        report_csv_path=csv_path,
        report_html_path=html_path,
        warnings=warnings,
    )
