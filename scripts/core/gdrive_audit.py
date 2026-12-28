"""Read-only audit of a legacy Google Drive account via the `rclone` CLI.

Every Drive-side operation here shells out to the external `rclone` binary against a
named, pre-configured remote (set up once with `rclone config`, remote type `drive`).
Nothing in this module ever walks or hashes a local "Google Drive for Desktop"
streaming-mount folder: Drive content is only ever reached through `rclone` commands
addressed at `<remote_name>:`, never through a local path standing in for it. The only
local filesystem writes this module performs are the two generated reports under
`reports/` and, only when a download is explicitly requested, new files under the fixed
`00_Inbox_Staging/from_gdrive_legacy` folder inside the vault. No existing local or
Drive-side file is ever moved, renamed, or deleted.
"""

from __future__ import annotations

import csv
import html
import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from scripts.core import common
from scripts.core import db

_GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."

# Google Docs/Sheets/Slides export to the same extension as the `--drive-export-formats`
# value rclone is given, so one string per MIME type covers both uses.
_GOOGLE_EXPORT_FORMATS: dict[str, str] = {
    "application/vnd.google-apps.document": "docx",
    "application/vnd.google-apps.spreadsheet": "xlsx",
    "application/vnd.google-apps.presentation": "pdf",
}

_REPORT_HEADER = ("bucket", "drive_path", "name", "mime_type", "md5", "modified_time", "local_match_path")

# (literal bucket name for reports, matching ClassifiedEntries/GdriveAuditResult attribute)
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
    """Drive entries classified into the four gdrive-audit buckets.

    Attributes:
        exact_dup_local: Entries whose MD5 matches a row already in `vault.db`.
        binary_unique_in_drive: Binary entries with no local match by hash or name.
        google_native_unique: Native Google Docs/Sheets/Slides; no local binary match
            is possible for these, so they are always unique.
        name_collision_diff_hash: Entries whose name matches a local file but whose
            hash did not match (or was unavailable).
    """

    exact_dup_local: list[dict] = field(default_factory=list)
    binary_unique_in_drive: list[dict] = field(default_factory=list)
    google_native_unique: list[dict] = field(default_factory=list)
    name_collision_diff_hash: list[dict] = field(default_factory=list)


@dataclass
class GdriveAuditResult:
    """Summary counts and report paths returned by `run_gdrive_audit`.

    Attributes:
        exact_dup_local: Count of entries in the `EXACT_DUP_LOCAL` bucket.
        binary_unique_in_drive: Count of entries in the `BINARY_UNIQUE_IN_DRIVE` bucket.
        google_native_unique: Count of entries in the `GOOGLE_NATIVE_UNIQUE` bucket.
        name_collision_diff_hash: Count of entries in the `NAME_COLLISION_DIFF_HASH` bucket.
        report_csv_path: Path to the generated `reports/gdrive_audit.csv`.
        report_html_path: Path to the generated `reports/gdrive_audit.html`.
    """

    exact_dup_local: int
    binary_unique_in_drive: int
    google_native_unique: int
    name_collision_diff_hash: int
    report_csv_path: Path
    report_html_path: Path


def _looks_shared_with_me(entry: dict) -> bool:
    """Best-effort check for whether `entry` looks like it is not part of "My Drive".

    Plain `rclone lsjson` output carries no universal, per-item flag for this: rclone's
    drive backend distinguishes "My Drive" from "Shared with me" only by which root it
    is told to list (its `--drive-shared-with-me` / `shared_with_me` setting), which can
    also be baked permanently into the remote's own `rclone config` entry and is not
    visible from a single listing's JSON. This only catches the rare case where a
    `Shared` field happens to be present and truthy; absent that (the common case), every
    entry is treated as part of "My Drive".

    Args:
        entry: One parsed `rclone lsjson` entry.

    Returns:
        True if `entry` carries an explicit marker indicating it is shared rather than
        owned.
    """
    return bool(entry.get("Shared"))


def list_drive_entries(
    remote_name: str, include_shared: bool = False, rclone_args: Sequence[str] = ()
) -> list[dict]:
    """List every file and folder in a configured rclone Google Drive remote.

    Runs `rclone lsjson --hash -R <remote_name>:` as a subprocess. This only ever talks
    to rclone's own Drive API client against the named remote, never a local
    "Google Drive for Desktop" streaming mount.

    Args:
        remote_name: Name of an `rclone config`-registered remote of type `drive`.
        include_shared: When False (default), apply a best-effort filter for items that
            look like they are not part of "My Drive" (see `_looks_shared_with_me`). This
            is explicitly best-effort, not authoritative: the exact behavior depends on
            how the remote itself was configured, which this function cannot inspect.
        rclone_args: Extra global rclone flags, e.g. from `common.rclone_password_args`.

    Returns:
        Parsed JSON entries as returned by `rclone lsjson`, each a dict with at least
        `Path`, `Name`, `MimeType`, `Size`, `ModTime`, `IsDir`, `ID`, and a `Hashes`
        object that may contain an `md5` key.

    Raises:
        GdriveAuditError: If the `rclone` binary is not found, it exits with a non-zero
            status, or its output is not valid JSON.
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
            f"rclone exited with status {result.returncode} listing remote '{remote_name}': "
            f"{result.stderr.strip()}"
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

    Pure aside from read-only lookups through `conn`: no subprocess calls, no
    filesystem writes. Safe to exercise directly with synthetic `drive_entries`.

    Args:
        conn: Open connection to the vault database (see `scripts.core.db.connect`).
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
    """Build one `gdrive_audit.csv` data row for `entry` in `bucket`.

    Args:
        bucket: Literal bucket name, e.g. `EXACT_DUP_LOCAL`.
        entry: A classified drive entry.

    Returns:
        A row matching `_REPORT_HEADER`. `local_match_path` is always blank: the entry
        dicts carry no matched local path, and this function has no database access to
        look one up.
    """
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
    """Render one heading-plus-table HTML fragment for a single bucket.

    Args:
        bucket_name: Literal bucket name, e.g. `EXACT_DUP_LOCAL`.
        entries: Drive entries in that bucket.

    Returns:
        A self-contained HTML fragment (no external resources).
    """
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
    """Render the self-contained `gdrive_audit.html` report.

    Args:
        classified: Buckets produced by `classify_drive_entries`.

    Returns:
        A complete HTML document with inline CSS only and no external resources or
        network calls, so it renders correctly when opened offline.
    """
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
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<title>Google Drive legacy audit</title>\n"
        f"<style>\n{style}</style>\n</head>\n<body>\n"
        "<h1>Google Drive legacy audit</h1>\n"
        f"<ul class=\"summary\">{summary}</ul>\n"
        f"{sections}"
        "</body>\n</html>\n"
    )


def write_gdrive_audit_reports(classified: ClassifiedEntries, _config: dict) -> tuple[Path, Path]:
    """Write the CSV and HTML gdrive-audit reports under `reports/`.

    Args:
        classified: Buckets produced by `classify_drive_entries`.
        _config: Loaded configuration. Unused: report paths are always repo-relative
            (`common.get_repo_root() / "reports"`), not vault-relative. Kept as a
            parameter for a stable, consistent call signature.

    Returns:
        A `(report_csv_path, report_html_path)` tuple.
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
    """Return a non-negative byte-size estimate for one Drive entry.

    rclone reports `Size: -1` for entries with no known size (e.g. native Google Docs
    before export), which must not be allowed to shrink a disk-space estimate.

    Args:
        entry: One parsed `rclone lsjson` entry.

    Returns:
        `entry["Size"]` if it is a non-negative integer, else 0.
    """
    size = entry.get("Size")
    return size if isinstance(size, int) and size >= 0 else 0


def _safe_dest_dir(staging_root: Path, drive_path: str) -> Path | None:
    """Resolve the destination directory for `drive_path`, confined to `staging_root`.

    Rejects anything that could otherwise escape the staging folder: a `..` path
    segment, or a `drive_path` that pathlib would treat as absolute (which would make
    `staging_root / parent` discard `staging_root` entirely).

    Args:
        staging_root: `00_Inbox_Staging/from_gdrive_legacy` under the vault root.
        drive_path: The entry's `Path` field, as reported by `rclone lsjson`.

    Returns:
        `staging_root` joined with the parent of `drive_path`, or None if `drive_path`
        is empty or would escape `staging_root`.
    """
    if not drive_path:
        return None
    parent = Path(drive_path).parent
    if parent.is_absolute() or ".." in parent.parts:
        return None
    return staging_root / parent


def _run_rclone_copy(args: list[str]) -> None:
    """Run an `rclone copy` subprocess and raise if it fails.

    Args:
        args: Full argument list, starting with `["rclone", "copy", ...]`.

    Raises:
        GdriveAuditError: If rclone exits with a non-zero status.
    """
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise GdriveAuditError(f"rclone copy failed: {result.stderr.strip()}")


def _copy_binary_entry(
    entry: dict, remote_name: str, staging_root: Path, rclone_args: Sequence[str] = ()
) -> bool:
    """Copy one binary Drive file into the staging folder, preserving its Drive path.

    Args:
        entry: A `binary_unique_in_drive` entry.
        remote_name: Name of the `rclone config`-registered Drive remote.
        staging_root: `00_Inbox_Staging/from_gdrive_legacy` under the vault root.
        rclone_args: Extra global rclone flags, e.g. from `common.rclone_password_args`.

    Returns:
        True if the copy succeeded, False if it was skipped after a failure.
    """
    drive_path = str(entry.get("Path") or entry.get("Name") or "")
    dest_dir = _safe_dest_dir(staging_root, drive_path)
    if dest_dir is None:
        print(f"gdrive-audit: skipping unsafe or empty Drive path {drive_path!r}", file=sys.stderr)
        return False
    try:
        _run_rclone_copy(["rclone", "copy", f"{remote_name}:{drive_path}", str(dest_dir), *rclone_args])
    except (GdriveAuditError, OSError) as exc:
        print(f"gdrive-audit: skipping {drive_path!r}: {exc}", file=sys.stderr)
        return False
    return True


def _stamp_drive_mod_time(exported: Path, mod_time: str) -> None:
    """Give an exported Google Doc/Sheet/Slide the document's Drive modification date.

    An export is a freshly generated file, so without this it would carry the export
    time, and `scan` would record that instead of the document's real date.

    Args:
        exported: Local file produced by the export.
        mod_time: Drive `ModTime` (RFC 3339) of the native document.
    """
    if not mod_time or not exported.is_file():
        return
    try:
        when = datetime.fromisoformat(mod_time.replace("Z", "+00:00"))
    except ValueError:
        return
    common.set_file_times(exported, when)


def _export_native_entry(
    entry: dict, remote_name: str, staging_root: Path, rclone_args: Sequence[str] = ()
) -> bool:
    """Export one native Google Doc/Sheet/Slide and write its sidecar JSON.

    Args:
        entry: A `google_native_unique` entry.
        remote_name: Name of the `rclone config`-registered Drive remote.
        staging_root: `00_Inbox_Staging/from_gdrive_legacy` under the vault root.
        rclone_args: Extra global rclone flags, e.g. from `common.rclone_password_args`.

    Returns:
        True if the export succeeded, False if it was skipped (unsupported MIME type,
        unsafe/empty path, or a failed `rclone copy`).
    """
    export_ext = _GOOGLE_EXPORT_FORMATS.get(entry.get("MimeType", ""))
    if export_ext is None:
        return False
    drive_path = str(entry.get("Path") or entry.get("Name") or "")
    dest_dir = _safe_dest_dir(staging_root, drive_path)
    if dest_dir is None:
        print(f"gdrive-audit: skipping unsafe or empty Drive path {drive_path!r}", file=sys.stderr)
        return False
    try:
        _run_rclone_copy(
            [
                "rclone",
                "copy",
                f"--drive-export-formats={export_ext}",
                f"{remote_name}:{drive_path}",
                str(dest_dir),
                *rclone_args,
            ]
        )
    except (GdriveAuditError, OSError) as exc:
        print(f"gdrive-audit: skipping export of {drive_path!r}: {exc}", file=sys.stderr)
        return False

    name = entry.get("Name", "")
    _stamp_drive_mod_time(dest_dir / f"{name}.{export_ext}", entry.get("ModTime", ""))
    drive_id = entry.get("ID", "")
    sidecar = {
        "id": drive_id,
        "name": name,
        "webViewLink": f"https://drive.google.com/open?id={drive_id}",
        "modifiedTime": entry.get("ModTime", ""),
    }
    sidecar_path = dest_dir / f"{name}.{export_ext}.json"
    sidecar_path.write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")
    return True


def download_unique_files(classified: ClassifiedEntries, remote_name: str, config: dict) -> int:
    """Download BINARY_UNIQUE_IN_DRIVE files and export GOOGLE_NATIVE_UNIQUE docs.

    Only ever called when the caller explicitly opted into downloads
    (`vault gdrive-audit --download-unique`). Every write lands under one staging
    folder; a failure on any single file is caught and skipped rather than aborting
    the whole run.

    Args:
        classified: Buckets produced by `classify_drive_entries`.
        remote_name: Name of the `rclone config`-registered Drive remote.
        config: Loaded configuration, used to resolve the vault root and the
            optional rclone config password source.

    Returns:
        Total count of files successfully downloaded or exported.
    """
    staging_root = common.get_vault_root(config) / "00_Inbox_Staging" / "from_gdrive_legacy"
    rclone_args = common.rclone_password_args(config)
    downloaded = 0
    for entry in classified.binary_unique_in_drive:
        if _copy_binary_entry(entry, remote_name, staging_root, rclone_args):
            downloaded += 1
    for entry in classified.google_native_unique:
        if _export_native_entry(entry, remote_name, staging_root, rclone_args):
            downloaded += 1
    return downloaded


def run_gdrive_audit(
    conn: sqlite3.Connection,
    config: dict,
    include_shared: bool = False,
    download_unique: bool = False,
) -> GdriveAuditResult:
    """Run the full read-only Google Drive audit and write its reports.

    Args:
        conn: Open connection to the vault database.
        config: Loaded configuration; reads `config["gdrive_legacy"]["rclone_remote"]`.
        include_shared: Forwarded to `list_drive_entries`.
        download_unique: If True, also download/export the two "unique" buckets into
            the inbox staging folder after checking free disk space.

    Returns:
        Counts per bucket and the paths of the two generated reports.

    Raises:
        GdriveAuditError: If `rclone_remote` is not configured, or if `rclone` is
            missing, fails, or returns unparseable output.
        InsufficientDiskSpaceError: If `download_unique` is True and the vault volume
            lacks enough free space for the estimated download size.
    """
    remote_name = (config.get("gdrive_legacy") or {}).get("rclone_remote")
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

    if download_unique:
        estimated_bytes = sum(_entry_size(e) for e in classified.binary_unique_in_drive)
        estimated_bytes += sum(_entry_size(e) for e in classified.google_native_unique)
        common.disk_space_guard(common.get_vault_root(config), estimated_bytes, label="gdrive-audit --download-unique")
        download_unique_files(classified, remote_name, config)

    return GdriveAuditResult(
        exact_dup_local=len(classified.exact_dup_local),
        binary_unique_in_drive=len(classified.binary_unique_in_drive),
        google_native_unique=len(classified.google_native_unique),
        name_collision_diff_hash=len(classified.name_collision_diff_hash),
        report_csv_path=csv_path,
        report_html_path=html_path,
    )
