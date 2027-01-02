"""Argument parser construction for the `vault` CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from scripts.core.services import vault_duplicates


def _add_storage_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register init, scan, intake, plan, apply, status, docs, and sync commands."""
    subparsers.add_parser("init", help="Create config.local.yaml and the vault database.")

    scan_parser = subparsers.add_parser("scan", help="Read-only scan of configured sources.")
    scan_parser.add_argument("--source", dest="source", default=None, help="Only scan this source_id.")
    scan_parser.add_argument(
        "--path", action="append", type=Path, help="Scan a specific file and its bundle partners; repeatable."
    )

    plan_parser = subparsers.add_parser("plan", help="Build the migration plan and reports.")
    plan_parser.add_argument(
        "--ai",
        "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI classifier for this run; --dial is a legacy alias.",
    )
    plan_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary to stdout.")

    apply_parser = subparsers.add_parser("apply", help="Lay files out under the vault root.")
    apply_parser.add_argument("--mode", choices=["clone", "copy"], default="clone")
    apply_parser.add_argument("--execute", action="store_true", help="Without this flag, apply is a dry-run.")

    subparsers.add_parser("docs", help="Generate README.md files and 00_CATALOG_INDEX.html.")

    sync_parser = subparsers.add_parser("sync", help="Sync a configured backup target.")
    sync_parser.add_argument(
        "--target", metavar="NAME", help="Configured key under sync_targets; omit to run included targets."
    )
    sync_parser.add_argument("--execute", action="store_true", help="Without this flag, sync is a dry-run.")

    intake_parser = subparsers.add_parser("intake", help="Incrementally scan and plan new inbox files.")
    intake_parser.add_argument(
        "--ai",
        "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI classifier for this run; --dial is a legacy alias.",
    )
    intake_parser.add_argument(
        "--path", action="append", type=Path, help="Scan only this inbox folder instead of inbox_paths; repeatable."
    )

    status_parser = subparsers.add_parser("status", help="Print a summary of the vault database.")
    status_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary to stdout.")


def _add_review_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register passport, content, signed-move, and recovery commands."""
    passport_parser = subparsers.add_parser(
        "passport-review", help="Create a local OCR naming proposal for a vault folder."
    )
    passport_parser.add_argument("--folder", required=True, help="Folder relative to the vault root.")
    passport_parser.add_argument("--report", required=True, help="Path for a new private JSON report.")

    passport_apply_parser = subparsers.add_parser(
        "passport-apply", help="Apply a reviewed passport naming report to vault copies."
    )
    passport_apply_parser.add_argument("--report", required=True, help="Private JSON report to apply.")
    passport_apply_parser.add_argument(
        "--execute", action="store_true", help="Without this flag, validate and print a dry-run summary."
    )

    review_parser = subparsers.add_parser("content-review", help="Prepare a private manifest for semantic renames.")
    review_parser.add_argument("--folder", help="Folder relative to the vault root (required unless --retry-ai).")
    review_parser.add_argument("--report", required=True, help="Path for a new private JSON report.")
    review_parser.add_argument(
        "--recognize",
        action="store_true",
        help="Run layered local recognition and, when enabled, AI vision into <report-stem>-recognition.json.",
    )
    review_parser.add_argument(
        "--ai",
        "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI provider during --recognize; --dial is a legacy alias.",
    )
    review_parser.add_argument(
        "--retry-ai",
        "--retry-dial",
        dest="retry_dial",
        action="store_true",
        help="Retry failed AI items in an existing recognition report; --retry-dial is a legacy alias.",
    )

    review_apply_parser = subparsers.add_parser("content-apply", help="Apply reviewed semantic names to vault copies.")
    review_apply_parser.add_argument("--report", required=True, help="Private JSON report to apply.")
    review_apply_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    content_plan_parser = subparsers.add_parser(
        "content-plan", help="Fill a content-review report from a YAML routes file (see config/routes.example.yaml)."
    )
    content_plan_parser.add_argument("--report", required=True, type=Path, help="Private content-review report.")
    content_plan_parser.add_argument("--routes", required=True, type=Path, help="Routes YAML file.")
    content_plan_parser.add_argument(
        "--recognition", type=Path, help="Optional recognition report whose DIAL doc_date values date renames."
    )
    content_plan_parser.add_argument("--write", action="store_true", help="Without this flag, only print the plan.")

    signed_review_parser = subparsers.add_parser(
        "signed-review", help="Prepare a private protected-file move manifest."
    )
    signed_review_parser.add_argument("--folder", required=True, help="Folder relative to the vault root.")
    signed_review_parser.add_argument("--report", required=True, type=Path, help="Path for a new private report.")
    signed_review_parser.add_argument(
        "--include", action="append", default=[], help="Explicit vault-relative case companion; repeatable."
    )

    signed_apply_parser = subparsers.add_parser(
        "signed-apply", help="Move or rename reviewed protected files, keeping signature extensions."
    )
    signed_apply_parser.add_argument("--report", required=True, type=Path, help="Private signed review report.")
    signed_apply_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    folder_move_parser = subparsers.add_parser(
        "folder-move", help="Move one indexed directory record (DICOM set, unpacked .asice) as a whole."
    )
    folder_move_parser.add_argument("--id", required=True, type=int, help="Index record ID of the directory.")
    folder_move_parser.add_argument("--to", required=True, help="Destination parent folder relative to the vault.")
    folder_move_parser.add_argument("--name", help="Optional new directory name.")
    folder_move_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    signed_flags_parser = subparsers.add_parser(
        "signed-flags", help="Strengthen applied protection flags from a verified protected-file inventory."
    )
    signed_flags_parser.add_argument("--report", required=True, type=Path, help="Private signed review report.")
    signed_flags_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    signed_recover_parser = subparsers.add_parser("signed-recover", help="Recover an interrupted protected-file move.")
    signed_recover_parser.add_argument("--journal", required=True, type=Path, help="Private pending journal.")
    signed_recover_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    recover_parser = subparsers.add_parser("recover-index", help="Verify and restore applied rows from a saved catalog.")
    recover_parser.add_argument("--catalog", type=Path, required=True, help="Pre-replan catalog snapshot.")
    recover_parser.add_argument("--mapping", type=Path, required=True, help="Private applied rename mapping.")
    recover_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")


def _add_maintenance_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register Drive, date, reconcile, duplicates, coverage, remove, and usage commands."""
    audit_parser = subparsers.add_parser("gdrive-audit", help="Read-only audit of legacy Google Drive.")
    audit_parser.add_argument("--include-shared", action="store_true", help="Include sharedWithMe items.")
    audit_parser.add_argument("--download-unique", action="store_true", help="Download BINARY_UNIQUE_IN_DRIVE files.")

    import_parser = subparsers.add_parser(
        "gdrive-import", help="Copy selected Google Drive folders/files into 00_INBOX, keeping dates."
    )
    import_parser.add_argument(
        "--path", action="append", required=True, help="Drive folder or file relative to the remote root; repeatable."
    )
    import_parser.add_argument("--execute", action="store_true", help="Without this flag, only list what would be copied.")

    set_date_parser = subparsers.add_parser("set-date", help="Set the date of one indexed vault file.")
    set_date_parser.add_argument("--path", required=True, help="File path relative to the vault root.")
    set_date_parser.add_argument("--date", required=True, help="ISO date or date-time, e.g. 2021-01-25T18:49.")
    set_date_parser.add_argument("--execute", action="store_true", help="Without this flag, validate only.")

    reconcile_parser = subparsers.add_parser(
        "reconcile-missing", help="Review and index copies deleted manually from a vault folder."
    )
    reconcile_parser.add_argument("--folder", help="Existing vault-relative folder to review recursively.")
    reconcile_parser.add_argument("--report", type=Path, required=True, help="Private review report.")
    reconcile_parser.add_argument("--execute", action="store_true", help="Apply a previously created review.")

    duplicates_parser = subparsers.add_parser(
        "duplicates", help="Review, then optionally delete, duplicate copies already in the vault."
    )
    duplicates_parser.add_argument("--report", type=Path, required=True, help="Private duplicate report.")
    duplicates_parser.add_argument("--folder", help="Limit the review to one vault-relative folder.")
    duplicates_parser.add_argument(
        "--perceptual", action="store_true", help="Also cluster visually similar images for review."
    )
    duplicates_parser.add_argument(
        "--max-distance",
        type=int,
        default=vault_duplicates.DEFAULT_MAX_DISTANCE,
        help="Perceptual-hash Hamming distance threshold out of 256 bits.",
    )
    duplicates_parser.add_argument("--execute", action="store_true", help="Delete the reviewed `remove` paths.")

    coverage_parser = subparsers.add_parser(
        "source-coverage",
        help="Read-only check that every file under a source's roots is held by the vault.",
    )
    coverage_parser.add_argument("--source", required=True, help="Source id whose enabled roots to check.")
    coverage_parser.add_argument("--report", type=Path, required=True, help="New private JSON report.")
    coverage_parser.add_argument(
        "--rehash", action="store_true", help="Hash every source file instead of reusing unchanged index hashes."
    )

    remove_parser = subparsers.add_parser(
        "remove",
        help="Delete one applied vault copy and record a content tombstone (dry-run by default).",
    )
    remove_parser.add_argument("--path", required=True, help="Vault-relative path of the applied file to remove.")
    remove_parser.add_argument(
        "--execute", action="store_true", help="Actually delete the vault copy and record the tombstone."
    )

    usage_parser = subparsers.add_parser("dial-usage", help="Save a private DIAL limits and usage snapshot.")
    usage_parser.add_argument("--report", type=Path, help="Path for a new private JSON report.")


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argument parser with all subcommands.

    Returns:
        A configured `ArgumentParser`.
    """
    parser = argparse.ArgumentParser(prog="vault", description="Personal vault organizer CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_storage_parsers(subparsers)
    _add_review_parsers(subparsers)
    _add_maintenance_parsers(subparsers)
    return parser
