"""Argument parsing and command dispatch for the `vault` CLI.

`bin/vault` is a thin shebang wrapper that calls `main()` here. Every
subcommand loads configuration, opens the database, delegates to the
relevant `scripts.core.*` module, and prints a short human-readable summary.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from scripts.core import apply as apply_mod
from scripts.core import catalog
from scripts.core import common
from scripts.core import content_plan
from scripts.core import db
from scripts.core import dial_api
from scripts.core import dial_usage
from scripts.core import file_dates
from scripts.core import gdrive_audit
from scripts.core import gdrive_import
from scripts.core import index_recovery
from scripts.core import passport_review
from scripts.core import plan as plan_mod
from scripts.core import recognize as recognize_mod
from scripts.core import reconcile
from scripts.core import remove as remove_mod
from scripts.core import scan as scan_mod
from scripts.core import signed_move
from scripts.core import source_coverage
from scripts.core import sync as sync_mod
from scripts.core import vault_duplicates


def _build_parser() -> argparse.ArgumentParser:
    """Construct the top-level argument parser with all subcommands.

    Returns:
        A configured `ArgumentParser`.
    """
    parser = argparse.ArgumentParser(prog="vault", description="Personal vault organizer CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init", help="Create config.local.yaml and the vault database.")

    scan_parser = subparsers.add_parser("scan", help="Read-only scan of configured sources.")
    scan_parser.add_argument("--source", dest="source", default=None, help="Only scan this source_id.")
    scan_parser.add_argument(
        "--path", action="append", type=Path, help="Scan a specific file and its bundle partners; repeatable."
    )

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

    plan_parser = subparsers.add_parser("plan", help="Build the migration plan and reports.")
    plan_parser.add_argument(
        "--ai", "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI classifier for this run; --dial is a legacy alias.",
    )

    apply_parser = subparsers.add_parser("apply", help="Lay files out under the vault root.")
    apply_parser.add_argument("--mode", choices=["clone", "copy"], default="clone")
    apply_parser.add_argument("--execute", action="store_true", help="Without this flag, apply is a dry-run.")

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
        "--ai", "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI provider during --recognize; --dial is a legacy alias.",
    )
    review_parser.add_argument(
        "--retry-ai", "--retry-dial",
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
    signed_apply_parser = subparsers.add_parser("signed-apply", help="Move or rename reviewed protected files, keeping signature extensions.")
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
    duplicates_parser.add_argument(
        "--execute", action="store_true", help="Delete the reviewed `remove` paths."
    )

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

    subparsers.add_parser("docs", help="Generate README.md files and 00_CATALOG_INDEX.html.")

    sync_parser = subparsers.add_parser("sync", help="Sync a configured backup target.")
    sync_parser.add_argument(
        "--target", metavar="NAME", help="Configured key under sync_targets; omit to run included targets."
    )
    sync_parser.add_argument("--execute", action="store_true", help="Without this flag, sync is a dry-run.")

    intake_parser = subparsers.add_parser("intake", help="Incrementally scan and plan new inbox files.")
    intake_parser.add_argument(
        "--ai", "--dial",
        dest="dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable the configured AI classifier for this run; --dial is a legacy alias.",
    )
    intake_parser.add_argument(
        "--path", action="append", type=Path, help="Scan only this inbox folder instead of inbox_paths; repeatable."
    )
    subparsers.add_parser("status", help="Print a summary of the vault database.")
    usage_parser = subparsers.add_parser("dial-usage", help="Save a private DIAL limits and usage snapshot.")
    usage_parser.add_argument("--report", type=Path, help="Path for a new private JSON report.")

    return parser


def cmd_init(_args: argparse.Namespace) -> int:
    """Handle `vault init`: create the local config and the vault database.

    Args:
        _args: Parsed CLI arguments (unused).

    Returns:
        Process exit code.
    """
    repo_root = common.get_repo_root()
    config_path = repo_root / common.DEFAULT_CONFIG_REL_PATH
    example_path = repo_root / common.EXAMPLE_CONFIG_REL_PATH

    if not config_path.exists():
        if not example_path.exists():
            print(f"Missing template: {example_path}", file=sys.stderr)
            return 1
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Created {config_path} from {example_path.name}. Edit vault_root and sources, then re-run init.")

    config = common.load_config(config_path)
    vault_root = common.get_vault_root(config)
    vault_root.mkdir(parents=True, exist_ok=True)

    usage = shutil.disk_usage(vault_root)
    print(f"Vault root: {vault_root} ({usage.free / 1e9:.1f} GB free)")

    db_path = common.get_db_path(config)
    db.init_db(db_path)
    print(f"Database ready at {db_path}")
    return 0


def cmd_scan(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault scan`.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    if args.path and not args.source:
        print("scan: --path requires --source", file=sys.stderr)
        return 1
    try:
        if args.path:
            stats = scan_mod.scan_selected_files(conn, config, args.source, args.path)
        else:
            stats = scan_mod.scan_all(conn, config, only_source=args.source)
    except ValueError as exc:
        print(f"scan: {exc}", file=sys.stderr)
        return 1
    for source_id, stat in stats.items():
        print(
            f"[{source_id}] seen={stat.files_seen} new={stat.files_new} "
            f"updated={stat.files_updated} bundles={stat.bundles_detected} errors={len(stat.errors)}"
        )
        for error in stat.errors:
            print(f"  ! {error}", file=sys.stderr)
    return 1 if args.path and any(stat.errors for stat in stats.values()) else 0


def cmd_gdrive_audit(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault gdrive-audit`.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    try:
        result = gdrive_audit.run_gdrive_audit(
            conn, config, include_shared=args.include_shared, download_unique=args.download_unique
        )
    except gdrive_audit.GdriveAuditError as exc:
        print(f"gdrive-audit failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"EXACT_DUP_LOCAL={result.exact_dup_local} "
        f"BINARY_UNIQUE_IN_DRIVE={result.binary_unique_in_drive} "
        f"GOOGLE_NATIVE_UNIQUE={result.google_native_unique} "
        f"NAME_COLLISION_DIFF_HASH={result.name_collision_diff_hash}"
    )
    print(f"Report: {result.report_csv_path}")
    print(f"Report: {result.report_html_path}")
    return 0


def cmd_gdrive_import(args: argparse.Namespace, config: dict, _conn: sqlite3.Connection) -> int:
    """Handle `vault gdrive-import`: copy selected Drive paths into a dated inbox folder.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration; reads `gdrive_legacy.rclone_remote`.
        _conn: Open database connection (unused; `intake` indexes the copies).

    Returns:
        Process exit code.
    """
    remote = (config.get("gdrive_legacy") or {}).get("rclone_remote")
    if not remote:
        print("gdrive-import: config.local.yaml is missing 'gdrive_legacy.rclone_remote'", file=sys.stderr)
        return 1
    dest_root = common.get_vault_root(config) / "00_INBOX" / f"gdrive_import_{datetime.now():%Y-%m-%d}"
    rclone_args = common.rclone_password_args(config)
    try:
        import_plan = gdrive_import.build_import_plan(remote, args.path, dest_root, rclone_args)
        kinds = {kind: sum(item.kind == kind for item in import_plan.items) for kind in ("binary", "google_native")}
        duplicates = sum(item.duplicate_name for item in import_plan.items)
        print(
            f"files={kinds['binary']} google_docs={kinds['google_native']} "
            f"known_size={import_plan.known_bytes / 1e6:.1f} MB duplicate_drive_names={duplicates}"
        )
        print(f"Destination: {dest_root}")
        if not args.execute:
            print("Dry-run: nothing copied. Re-run with --execute.")
            return 0
        ledger_path = common.report_path("gdrive_import", f"gdrive_import_{datetime.now():%Y%m%d_%H%M%S}.json")
        ledger = gdrive_import.execute_import(import_plan, remote, ledger_path, rclone_args)
    except gdrive_import.GdriveImportError as exc:
        print(f"gdrive-import: {exc}", file=sys.stderr)
        return 1
    failed = [entry for entry in ledger if not entry["verified"]]
    print(f"Copied and verified {len(ledger) - len(failed)} of {len(ledger)} file(s). Private ledger: {ledger_path}")
    for entry in failed:
        print(f"  ! {entry['drive_path']}: {entry['note']}", file=sys.stderr)
    print(f'Next: ./bin/vault intake --path "{dest_root}"')
    return 1 if failed else 0


def cmd_set_date(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault set-date`: set one indexed vault file's creation and modification date.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    try:
        when = datetime.fromisoformat(args.date)
        result = file_dates.set_indexed_file_date(conn, config, args.path, when, execute=args.execute)
    except (ValueError, file_dates.SetDateError) as exc:
        print(f"set-date: {exc}", file=sys.stderr)
        return 1
    print(f"[{result.record_id}] {args.path}")
    print(f"  index before: created={result.old_dates[0]} modified={result.old_dates[1]}")
    print(f"  {'now' if args.execute else 'would be'}: created={result.new_dates[0]} modified={result.new_dates[1]}")
    if not args.execute:
        print("Dry-run: nothing changed. Re-run with --execute.")
    elif not result.birthtime_set:
        print("NOTE: SetFile is unavailable; only the modification time was set.", file=sys.stderr)
    return 0


def _config_with_dial_override(config: dict, override: bool | None) -> dict:
    """Override the active AI configuration for one CLI invocation.

    Args:
        config: Loaded configuration.
        override: `True`/`False` to enable or disable AI, or `None` to keep the configured value.

    Returns:
        The original config when override is None; otherwise a copy with the active
        `ai_api` or legacy `dial_api` block copied and `enabled` overridden.
    """
    if override is None:
        return config
    key = "ai_api" if isinstance(config.get("ai_api"), dict) else "dial_api"
    provider_config = dict(config.get(key) or {})
    provider_config["enabled"] = override
    return {**config, key: provider_config}


def cmd_plan(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault plan`.

    Args:
        args: Parsed CLI arguments; `args.dial` overrides the active provider's `enabled` setting for
            this run only when it is True or False, or leaves it as configured
            when None.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    rules = common.load_rules()
    media_filter = common.load_media_filter(config=config)
    result = plan_mod.build_plan(conn, _config_with_dial_override(config, args.dial), rules, media_filter)
    print(
        f"total={result.total_files} duplicates={result.duplicates} bundles={result.bundles} "
        f"needs_llm={result.needs_llm} excluded_media={result.excluded_media} "
        f"dial_classified={result.dial_classified}"
    )
    print(f"Report: {result.migration_plan_csv}")
    print(f"Report: {result.needs_llm_json}")
    print(f"Report: {result.taxonomy_diff_yaml}")
    print(f"Report: {result.excluded_media_csv}")
    return 0


def cmd_apply(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault apply`.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    try:
        stats = apply_mod.apply_plan(conn, config, mode=args.mode, execute=args.execute)
    except common.InsufficientDiskSpaceError as exc:
        print(f"apply aborted: {exc}", file=sys.stderr)
        return 1
    verb = "Applied" if args.execute else "Would apply"
    print(
        f"{verb} {stats.applied}/{stats.planned} files (mode={stats.mode}, "
        f"skipped_duplicates={stats.skipped_duplicates}, bytes={stats.bytes_copied})"
    )
    for error in stats.errors:
        print(f"  ! {error}", file=sys.stderr)
    if not args.execute:
        print("Dry-run only. Re-run with --execute to write files.")
    return int(any(error.startswith("ERROR:") for error in stats.errors))


def cmd_docs(_args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault docs`.

    Args:
        _args: Parsed CLI arguments (unused).
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    readme_count = catalog.generate_readmes(conn, config)
    index_path = catalog.generate_catalog_index(conn, config)
    report_path = plan_mod.refresh_reports(conn)
    print(f"Generated {readme_count} README.md files")
    print(f"Catalog index: {index_path}")
    print(f"Migration report: {report_path}")
    return 0


def _run_content_recognition(
    conn: sqlite3.Connection, config: dict, report_path: Path, dial_override: bool | None
) -> Path:
    """Run layered recognition for entries in a freshly created content-review report.

    Never sends files flagged `never_send_to_llm` (by database flag or `rules.yaml`
    pattern on either source or vault path) to DIAL.

    Args:
        conn: Open vault database connection.
        config: Loaded vault configuration.
        report_path: Newly written content-review manifest.
        dial_override: Explicit `--ai`/`--no-ai` override, or None.

    Returns:
        Path to the written private `<report-stem>-recognition.json` file (`0600`).
    """
    report = json.loads(report_path.read_text(encoding="utf-8"))
    root = common.get_vault_root(config)
    rules = common.load_rules()
    blocked_patterns = rules.get("never_send_to_llm", [])
    effective_config = _config_with_dial_override(config, dial_override)
    use_dial = dial_api.is_enabled(effective_config)

    items: list[tuple[Path, bool]] = []
    entries = report.get("entries", [])
    for entry in entries:
        rel_path = entry["current_path"]
        record = db.get_by_id(conn, entry["record_id"])
        blocked = (
            record is None
            or record.security_flag == "never_send_to_llm"
            or common.match_any_pattern(blocked_patterns, record.source_path)
            or common.match_any_pattern(blocked_patterns, rel_path)
        )
        items.append((root / rel_path, not blocked))

    results = recognize_mod.recognize_files(root, items, effective_config, use_dial=use_dial)
    out_path = report_path.with_name(f"{report_path.stem}-recognition.json")
    payload = {"version": 1, "report": str(report_path), "use_dial": use_dial, "items": results}
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    local_good = sum(1 for item in results if item["local"].get("good"))
    dial_called = sum(
        1 for item in results if not item.get("dial_skipped") and "dial_reused_from" not in item
    )
    dial_reused = sum(1 for item in results if "dial_reused_from" in item)
    dial_skipped = sum(1 for item in results if item.get("dial_skipped"))
    dial_errors = sum(1 for item in results if item.get("dial_error"))
    needs_agent = sum(1 for item in results if item.get("needs_agent_review"))
    print(
        f"Recognized {len(results)} file(s): local_good={local_good}, dial_called={dial_called}, "
        f"dial_reused={dial_reused}, dial_skipped={dial_skipped}, dial_errors={dial_errors}, "
        f"needs_agent_review={needs_agent}."
    )
    print(f"Private recognition report: {out_path}")
    return out_path


def cmd_passport_review(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Create a local OCR proposal for a selected folder without changing the vault.

    Args:
        args: Parsed command arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    is_content = getattr(args, "command", None) == "content-review"
    report_path = Path(args.report)
    if is_content and getattr(args, "retry_dial", False):
        if args.folder or args.recognize:
            print("--retry-ai works on an existing report; omit --folder and --recognize.", file=sys.stderr)
            return 2
        return _retry_content_dial(report_path, config)
    if not args.folder:
        print("--folder is required.", file=sys.stderr)
        return 2
    try:
        total, proposed, errors = passport_review.create_review(
            conn, config, args.folder, report_path,
            content_review=is_content,
        )
    except passport_review.PassportReviewError as exc:
        print(f"Review failed: {exc}", file=sys.stderr)
        return 1
    print(f"Reviewed {total} file(s); {proposed} name proposal(s); {errors} error(s).")
    print(f"Private review report: {args.report}")
    if is_content and getattr(args, "recognize", False):
        if errors:
            print("Skipping --recognize because the review manifest reported errors.", file=sys.stderr)
            return 1
        try:
            _run_content_recognition(conn, config, report_path, getattr(args, "dial", None))
        except (OSError, json.JSONDecodeError, recognize_mod.RecognitionError) as exc:
            print(f"Recognition failed: {exc}", file=sys.stderr)
            return 1
    print("All proposals require human review. No files have been renamed.")
    return 1 if errors else 0


def cmd_passport_apply(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Apply a reviewed naming report to indexed vault copies.

    Args:
        args: Parsed command arguments.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    new_folders: list[str] = []
    try:
        files, folders = passport_review.apply_review(
            conn, config, Path(args.report), execute=args.execute, new_folders=new_folders
        )
    except passport_review.PassportReviewError as exc:
        print(f"Review apply failed: {exc}", file=sys.stderr)
        return 1
    if args.execute:
        try:
            readmes = catalog.generate_readmes(conn, config)
            catalog_path = catalog.generate_catalog_index(conn, config)
            migration_report = plan_mod.refresh_reports(conn)
        except (OSError, sqlite3.Error) as exc:
            print(
                f"Index is up to date, but generated documentation or report refresh failed: {exc}. "
                "Run `./bin/vault docs` to retry.",
                file=sys.stderr,
            )
            return 1
        print(f"Renamed or moved {files} file(s) and renamed {folders} folder(s); vault index updated.")
        print(f"Refreshed {readmes} generated README file(s) and catalog: {catalog_path}")
        print(f"Migration report: {migration_report}")
        if files or folders:
            report_path = Path(args.report)
            applied_report = report_path.with_name(f"{report_path.stem}-applied{report_path.suffix}")
            print(f"Applied report: {applied_report}")
        else:
            print("No path changes were needed; no applied report was created.")
        print("Source originals outside the vault were not changed.")
    else:
        print(f"Dry-run: would rename or move {files} file(s) and rename {folders} folder(s).")
        for folder in new_folders:
            print(f"  would create new folder: {folder}")
        print("No files, folders, or database records were changed. Add --execute to apply.")
    return 0


def cmd_content_plan(args: argparse.Namespace, config: dict, _conn: sqlite3.Connection) -> int:
    """Fill suggested folders and names of a content-review report from routes YAML."""
    try:
        routes = content_plan.load_routes(args.routes)
        review = json.loads(args.report.read_text(encoding="utf-8"))
        changes = content_plan.plan_review(review, routes, common.get_vault_root(config), args.recognition)
    except (content_plan.ContentPlanError, OSError, json.JSONDecodeError, KeyError) as exc:
        print(f"Content plan failed: {exc}", file=sys.stderr)
        return 1
    for current, planned in changes:
        print(f"  {current} -> {planned}")
    missing = content_plan.unknown_renames(review, routes)
    if missing:
        print(f"Rename keys without a matching file: {', '.join(missing)}", file=sys.stderr)
    print(f"Planned {len(changes)} change(s) for {len(review['entries'])} entries.")
    if not args.write:
        print("Report not changed. Add --write, then run content-apply.")
        return 0
    content_plan.write_private_json(args.report, review)
    print(f"Updated private review report: {args.report}")
    return 0


def _retry_content_dial(report_path: Path, config: dict) -> int:
    """Retry failed DIAL calls in `<report-stem>-recognition.json` and rewrite it privately."""
    recognition_path = report_path.with_name(f"{report_path.stem}-recognition.json")
    try:
        payload = json.loads(recognition_path.read_text(encoding="utf-8"))
        retried, still = recognize_mod.retry_failed(common.get_vault_root(config), payload, config)
        if retried:
            content_plan.write_private_json(recognition_path, payload)
    except (OSError, json.JSONDecodeError, KeyError, recognize_mod.RecognitionError) as exc:
        print(f"Recognition retry failed: {exc}", file=sys.stderr)
        return 1
    print(f"Retried {retried} failed DIAL item(s); {still} still failing.")
    return 1 if still else 0


def cmd_signed_review(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Create a private manifest of potentially signed files and their indexed partners."""
    try:
        count = signed_move.create_review(conn, config, args.folder, args.report, include=args.include)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protected review failed: {exc}", file=sys.stderr)
        return 1
    print(f"Reviewed {count} protected file(s) and case companion(s); no destinations have been proposed.")
    print(f"Private review report: {args.report}")
    print("Verify case membership and destinations manually; signatures were not validated.")
    return 0


def cmd_signed_apply(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Apply a manually reviewed protected-file move, preserving current names."""
    try:
        count, folders = signed_move.apply_review(conn, config, args.report, execute=args.execute)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protected move failed: {exc}", file=sys.stderr)
        return 1
    if not args.execute:
        print(f"Dry-run: would move or rename {count} case file(s), keeping signature extensions.")
        for folder in folders:
            print(f"  would create new folder: {folder}")
        print("No files or index records were changed. Add --execute to apply.")
        return 0
    print(f"Moved or renamed {count} case file(s), keeping signature extensions.")
    if count:
        print(f"Applied journal: {args.report.with_name(f'{args.report.stem}-applied.json')}")
        try:
            cmd_docs(args, config, conn)
        except (OSError, sqlite3.Error) as exc:
            print(f"Move committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_folder_move(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Move one indexed directory record without touching its contents."""
    try:
        current, new, folders = signed_move.move_folder_record(
            conn, config, args.id, args.to, new_name=args.name, execute=args.execute
        )
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Directory move failed: {exc}", file=sys.stderr)
        return 1
    verb = "Moved" if args.execute else "Dry-run: would move"
    print(f"{verb} {current} -> {new}")
    for folder in folders:
        print(f"  {'created' if args.execute else 'would create'} folder: {folder}")
    if not args.execute:
        print("No files or index records were changed. Add --execute to apply.")
        return 0
    try:
        cmd_docs(args, config, conn)
    except (OSError, sqlite3.Error) as exc:
        print(f"Move committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
        return 1
    return 0


def cmd_signed_recover(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Recover or finalize an interrupted protected-file move from its journal."""
    try:
        state, count = signed_move.recover_pending(conn, config, args.journal, execute=args.execute)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protected recovery failed: {exc}", file=sys.stderr)
        return 1
    action = "restore" if state == "before" else "finalize"
    print(f"{'Completed' if args.execute else 'Dry-run:'} {action} for {count} journaled file(s).")
    if args.execute:
        try:
            cmd_docs(args, config, conn)
        except (OSError, sqlite3.Error) as exc:
            print(f"Recovery completed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_signed_flags(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Strengthen protection flags without changing files or destinations."""
    try:
        count = signed_move.refresh_protection_flags(conn, config, args.report, execute=args.execute)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protection flag update failed: {exc}", file=sys.stderr)
        return 1
    print(f"{'Updated' if args.execute else 'Dry-run: would update'} {count} protection flag(s).")
    print("No files or destinations were changed. Signature validity was not checked.")
    if args.execute and count:
        try:
            cmd_docs(args, config, conn)
        except (OSError, sqlite3.Error) as exc:
            print(f"Flags committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_recover_index(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Check historical destinations and optionally restore their applied status."""
    try:
        count = index_recovery.recover(conn, config, args.catalog, args.mapping, execute=args.execute)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f"Index recovery failed: {exc}", file=sys.stderr)
        return 1
    action = "Restored" if args.execute else "Dry-run: would restore"
    print(f"{action} {count} verified index records. No vault files were copied or moved.")
    return 0


def cmd_reconcile_missing(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Review missing copies or apply an already reviewed report."""
    if args.execute == bool(args.folder):
        print("reconcile-missing: use --folder for review, or --execute for an existing report", file=sys.stderr)
        return 1
    try:
        if not args.execute:
            entries = reconcile.create_review(conn, config, args.folder, args.report)
            print(f"Review: {len(entries)} missing indexed file(s). No index records changed.")
            for entry in entries:
                print(f"  {entry['id']}: {entry['vault_path']}")
            print(f"Private report: {args.report}")
            print("Review every entry; use the same --report with --execute to update the index.")
            return 0
        count, additional = reconcile.apply_review(conn, config, args.report)
    except (reconcile.ReconcileError, sqlite3.Error) as exc:
        print(f"reconcile-missing: {exc}", file=sys.stderr)
        return 1
    print(f"Recorded {count} missing file(s); suppressed {additional} pending record(s). No files were deleted.")
    try:
        report_path = plan_mod.refresh_reports(conn)
    except (OSError, sqlite3.Error) as exc:
        print(f"Index updated, but report refresh failed: {exc}. Run `./bin/vault docs` to retry.", file=sys.stderr)
        return 1
    print(f"Migration report: {report_path}")
    print("Vault README files and catalog were not refreshed; run `./bin/vault docs` after reviewing overwrites.")
    return 0


def cmd_remove(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Remove one applied vault copy and record a content tombstone."""
    try:
        plan = remove_mod.remove_file(conn, config, args.path, execute=args.execute)
    except (remove_mod.RemoveError, sqlite3.Error, OSError) as exc:
        print(f"remove: {exc}", file=sys.stderr)
        return 1
    if not plan.executed:
        print(
            f"Dry-run: would remove {plan.rel_path} (id={plan.record_id}, "
            f"{plan.size_bytes} bytes, sha256={plan.sha256[:12]}...)."
        )
        print("Re-run with --execute to delete the vault copy and record a content tombstone.")
        return 0
    print(
        f"Removed {plan.rel_path} (id={plan.record_id}); "
        f"recorded content tombstone and suppressed {plan.suppressed_additional} pending record(s)."
    )
    try:
        cmd_docs(args, config, conn)
    except (OSError, sqlite3.Error) as exc:
        print(f"File removed and tombstoned, but docs refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
        return 1
    return 0


def cmd_source_coverage(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Report which source files are held by the vault, without changing anything."""
    try:
        result = source_coverage.check_source(conn, config, args.source, args.report, rehash=args.rehash)
    except (source_coverage.SourceCoverageError, sqlite3.Error, OSError) as exc:
        print(f"source-coverage: {exc}", file=sys.stderr)
        return 1
    counts = result.counts
    print(f"Checked {len(result.entries)} file(s) of {args.source}:")
    for category in source_coverage.CATEGORIES:
        print(f"  {category}: {counts[category]}")
    print("Folders:")
    for summary in result.folders:
        details = ", ".join(f"{name}={summary.counts[name]}" for name in source_coverage.CATEGORIES if summary.counts[name])
        mark = "ok" if summary.deletable else "KEEP"
        print(f"  [{mark}] {summary.folder}: {details}")
    if result.errors:
        print(f"{len(result.errors)} read error(s); the check is incomplete:", file=sys.stderr)
        for error in result.errors[:20]:
            print(f"  {error}", file=sys.stderr)
    print(f"Private report: {result.report_path}")
    print("No files or index records changed.")
    return 0 if not result.errors and counts[source_coverage.NOT_IN_VAULT] == 0 else 2


def cmd_duplicates(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Review duplicate vault copies or delete those confirmed in a report."""
    try:
        if not args.execute:
            payload = vault_duplicates.create_review(
                conn,
                config,
                args.report,
                folder=args.folder,
                perceptual=args.perceptual,
                max_distance=args.max_distance,
            )
            removable = sum(len(group["remove"]) for group in payload["exact_groups"])
            print(
                f"Scanned {payload['scanned_files']} file(s): {len(payload['exact_groups'])} exact group(s), "
                f"{removable} proposed removal(s), {len(payload['similar_images'])} similar image cluster(s)."
            )
            print(f"Private report: {args.report}")
            print("Edit `keep`/`remove` if needed; use the same --report with --execute to delete. No files changed.")
            return 0
        if args.folder or args.perceptual:
            print("duplicates: --execute takes only --report", file=sys.stderr)
            return 1
        count = vault_duplicates.apply_review(conn, config, args.report)
    except (vault_duplicates.DuplicateError, sqlite3.Error) as exc:
        print(f"duplicates: {exc}", file=sys.stderr)
        return 1
    print(f"Deleted {count} duplicate file(s) and recorded content tombstones.")
    try:
        plan_mod.refresh_reports(conn)
    except (OSError, sqlite3.Error) as exc:
        print(f"Report refresh failed: {exc}. Run `./bin/vault docs` to retry.", file=sys.stderr)
        return 1
    print("Run `./bin/vault docs` to regenerate vault README files and the catalog.")
    return 0


def cmd_sync(args: argparse.Namespace, config: dict) -> int:
    """Handle `vault sync`.

    Args:
        args: Parsed CLI arguments.
        config: Loaded configuration.

    Returns:
        Process exit code.
    """
    targets = [args.target] if args.target else None
    try:
        results = sync_mod.sync_all(config, targets=targets, execute=args.execute)
    except (sync_mod.SyncSafetyError, common.VaultConfigError, ValueError) as exc:
        print(f"sync: {exc}", file=sys.stderr)
        return 1
    if not results:
        print("sync: no configured targets selected")
        return 0
    failed = False
    for result in results:
        if result.skipped_reason:
            print(f"[{result.target}] skipped: {result.skipped_reason}")
            continue
        if result.returncode:
            print(
                f"[{result.target}] failed with exit code {result.returncode} (log: {result.log_path})",
                file=sys.stderr,
            )
            failed = True
            continue
        verb = "synced" if result.executed else "would sync"
        print(f"[{result.target}] {verb} {result.files_would_transfer} files (log: {result.log_path})")
    return 1 if failed else 0


def cmd_intake(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault intake`: scan inbox-like locations, then re-plan.

    Args:
        args: Parsed CLI arguments; `args.dial` overrides the active provider's `enabled` setting for
            this run only when it is True or False, or leaves it as configured
            when None.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    if args.path:
        missing = [str(p) for p in args.path if not p.expanduser().is_dir()]
        if missing:
            print(f"intake: not a folder: {', '.join(missing)}", file=sys.stderr)
            return 1
        config = {**config, "inbox_paths": [str(p.expanduser()) for p in args.path]}
    stat = scan_mod.scan_inbox(conn, config)
    print(f"[inbox] seen={stat.files_seen} new={stat.files_new} updated={stat.files_updated}")
    rules = common.load_rules()
    media_filter = common.load_media_filter(config=config)
    result = plan_mod.build_plan(conn, _config_with_dial_override(config, args.dial), rules, media_filter)
    print(
        f"Re-planned: total={result.total_files} needs_llm={result.needs_llm} "
        f"dial_classified={result.dial_classified}"
    )
    return 0


def cmd_status(_args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault status`.

    Args:
        _args: Parsed CLI arguments (unused).
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    counts = db.count_by_status(conn)
    vault_root = common.get_vault_root(config)
    usage = shutil.disk_usage(vault_root) if vault_root.exists() else None
    print("Status by lifecycle stage:")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    if usage is not None:
        print(f"Free space at {vault_root}: {usage.free / 1e9:.1f} GB")
    audit_csv = common.report_path("audit", "gdrive_audit.csv")
    print(f"gdrive-audit report present: {audit_csv.exists()}")
    return 0


def main(argv: list[str]) -> int:
    """CLI entry point.

    Args:
        argv: Command-line arguments, excluding the program name.

    Returns:
        Process exit code.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        return cmd_init(args)

    try:
        config = common.load_config()
    except common.VaultConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.command == "sync":
        return cmd_sync(args, config)

    if args.command == "dial-usage":
        try:
            report = args.report
            if report is None:
                report = common.report_path("dial", f"dial_usage_{datetime.now():%Y%m%d_%H%M%S}.json")
                common.ensure_parent_dir(report)
            return 0 if dial_usage.create_snapshot(config, report) else 1
        except (dial_usage.DialUsageError, OSError, ValueError) as exc:
            print(f"dial-usage: {exc}", file=sys.stderr)
            return 1

    try:
        db_path = common.get_db_path(config)
        conn = db.connect(db_path)
    except common.VaultConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        handlers = {
            "scan": cmd_scan,
            "gdrive-audit": cmd_gdrive_audit,
            "gdrive-import": cmd_gdrive_import,
            "set-date": cmd_set_date,
            "plan": cmd_plan,
            "apply": cmd_apply,
            "passport-review": cmd_passport_review,
            "passport-apply": cmd_passport_apply,
            "content-review": cmd_passport_review,
            "content-apply": cmd_passport_apply,
            "content-plan": cmd_content_plan,
            "signed-review": cmd_signed_review,
            "signed-apply": cmd_signed_apply,
            "signed-flags": cmd_signed_flags,
            "folder-move": cmd_folder_move,
            "signed-recover": cmd_signed_recover,
            "recover-index": cmd_recover_index,
            "reconcile-missing": cmd_reconcile_missing,
            "duplicates": cmd_duplicates,
            "remove": cmd_remove,
            "source-coverage": cmd_source_coverage,
            "docs": cmd_docs,
            "intake": cmd_intake,
            "status": cmd_status,
        }
        return handlers[args.command](args, config, conn)
    except common.InsufficientDiskSpaceError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()


def console_main() -> int:
    """Run the CLI using the current process arguments.

    Returns:
        Process exit code.
    """
    return main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
