"""Subcommand handlers for the `vault` CLI."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from scripts.core.infra import common, db, fs_safe
from scripts.core.infra.ai import dial_usage
from scripts.core.services import (
    apply as apply_mod,
)
from scripts.core.services import (
    catalog,
    content_plan,
    file_dates,
    gdrive_audit,
    gdrive_import,
    index_recovery,
    passport_review,
    reconcile,
    signed_move,
    source_coverage,
    vault_duplicates,
)
from scripts.core.services import (
    plan as plan_mod,
)
from scripts.core.services import (
    recognize as recognize_mod,
)
from scripts.core.services import (
    remove as remove_mod,
)
from scripts.core.services import (
    scan as scan_mod,
)
from scripts.core.services import (
    sync as sync_mod,
)


def _refresh_vault_docs(conn: sqlite3.Connection, config: common.VaultConfigInput) -> tuple[int, Path, Path]:
    """Regenerate folder READMEs, catalog HTML, and index-derived reports."""
    readme_count = catalog.generate_readmes(conn, config)
    index_path = catalog.generate_catalog_index(conn, config)
    report_path = plan_mod.refresh_reports(conn)
    print(f"Generated {readme_count} README.md files")
    print(f"Catalog index: {index_path}")
    print(f"Migration report: {report_path}")
    return readme_count, index_path, report_path


def _config_with_dial_override(config: common.VaultConfigInput, override: bool | None) -> common.VaultConfigInput:
    """Override the active AI configuration's `enabled` flag for one CLI run."""
    if override is None:
        return config
    cfg_map = common.ensure_config_dict(config)
    key = "ai_api" if isinstance(cfg_map.get("ai_api"), dict) else "dial_api"
    provider_config = dict(cfg_map.get(key) or {})
    provider_config["enabled"] = override
    return {**cfg_map, key: provider_config}


def cmd_init(_args: argparse.Namespace) -> int:
    """Handle `vault init`: create the local config and vault database."""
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

    try:
        config = common.load_vault_config(config_path)
        vault_root = common.get_vault_root(config)
        db_path = common.get_db_path(config)
    except common.VaultConfigError as exc:
        print(f"init: {exc}", file=sys.stderr)
        return 1
    vault_root.mkdir(parents=True, exist_ok=True)

    usage = shutil.disk_usage(vault_root)
    print(f"Vault root: {vault_root} ({usage.free / 1e9:.1f} GB free)")

    try:
        db.init_db(db_path)
    except OSError as exc:
        print(f"init: {exc}", file=sys.stderr)
        return 1
    print(f"Database ready at {db_path}")
    return 0


def cmd_scan(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault scan`."""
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


def cmd_gdrive_audit(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault gdrive-audit`."""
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
    for warning in result.warnings:
        print(warning, file=sys.stderr)
    return 0


def cmd_gdrive_import(args: argparse.Namespace, config: common.VaultConfigInput, _conn: sqlite3.Connection) -> int:
    """Handle `vault gdrive-import`."""
    remote = (common.ensure_config_dict(config).get("gdrive_legacy") or {}).get("rclone_remote")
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
    except (gdrive_import.GdriveImportError, OSError) as exc:
        print(f"gdrive-import: {exc}", file=sys.stderr)
        return 1
    failed = [entry for entry in ledger if not entry["verified"]]
    print(f"Copied and verified {len(ledger) - len(failed)} of {len(ledger)} file(s). Private ledger: {ledger_path}")
    for entry in failed:
        print(f"  ! {entry['drive_path']}: {entry['note']}", file=sys.stderr)
    print(f'Next: ./bin/vault intake --path "{dest_root}"')
    return 1 if failed else 0


def cmd_set_date(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault set-date`."""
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


def cmd_plan(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault plan`."""
    rules = common.load_rules()
    media_filter = common.load_media_filter(config=config)
    try:
        result = plan_mod.build_plan(conn, _config_with_dial_override(config, args.dial), rules, media_filter)
    except OSError as exc:
        print(f"plan: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        payload = {
            "total_files": result.total_files,
            "duplicates": result.duplicates,
            "bundles": result.bundles,
            "needs_llm": result.needs_llm,
            "excluded_media": result.excluded_media,
            "dial_classified": result.dial_classified,
            "reports": {
                "migration_plan_csv": str(result.migration_plan_csv),
                "needs_llm_json": str(result.needs_llm_json),
                "taxonomy_diff_yaml": str(result.taxonomy_diff_yaml),
                "excluded_media_csv": str(result.excluded_media_csv),
            },
            "warnings": result.warnings,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    for warning in result.warnings:
        print(warning, file=sys.stderr)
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


def cmd_apply(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault apply`."""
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


def cmd_docs(_args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault docs`."""
    try:
        _refresh_vault_docs(conn, config)
    except OSError as exc:
        print(f"docs: {exc}", file=sys.stderr)
        return 1
    return 0


def _retry_content_dial(conn: sqlite3.Connection, config: common.VaultConfigInput, report_path: Path) -> int:
    """Retry failed AI calls in `<report-stem>-recognition.json` and rewrite it privately."""
    recognition_path = report_path.with_name(f"{report_path.stem}-recognition.json")
    try:
        payload = fs_safe.read_json_no_symlink(recognition_path, private_label="Recognition report")
        retried, still = recognize_mod.retry_failed(conn, config, report_path, payload)
        if retried:
            content_plan.write_private_json(recognition_path, payload)
    except (
        OSError, UnicodeDecodeError, json.JSONDecodeError, fs_safe.UnsafePathError,
        common.VaultConfigError, recognize_mod.RecognitionError,
    ) as exc:
        print(f"Recognition retry failed: {exc}", file=sys.stderr)
        return 1
    print(f"Retried {retried} failed DIAL item(s); {still} still failing.")
    return 1 if still else 0


def cmd_passport_review(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `passport-review` and `content-review`."""
    is_content = getattr(args, "command", None) == "content-review"
    report_path = Path(args.report)
    if is_content and getattr(args, "retry_dial", False):
        if args.folder or args.recognize:
            print("--retry-ai works on an existing report; omit --folder and --recognize.", file=sys.stderr)
            return 2
        return _retry_content_dial(conn, config, report_path)
    if not args.folder:
        print("--folder is required.", file=sys.stderr)
        return 2
    try:
        total, proposed, errors = passport_review.create_review(
            conn, config, args.folder, report_path, content_review=is_content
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
            effective = _config_with_dial_override(config, getattr(args, "dial", None))
            out_path, results = recognize_mod.run_content_recognition(conn, effective, report_path)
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
        except (OSError, common.VaultConfigError, recognize_mod.RecognitionError) as exc:
            print(f"Recognition failed: {exc}", file=sys.stderr)
            return 1
    print("All proposals require human review. No files have been renamed.")
    return 1 if errors else 0


def cmd_passport_apply(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `passport-apply` and `content-apply`."""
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


def cmd_content_plan(args: argparse.Namespace, config: common.VaultConfigInput, _conn: sqlite3.Connection) -> int:
    """Handle `content-plan`."""
    try:
        routes = content_plan.load_routes(args.routes)
        review = fs_safe.read_json_no_symlink(args.report, private_label="Review report")
        if not isinstance(review, dict):
            raise content_plan.ContentPlanError("Review report must be a JSON object")
        changes = content_plan.plan_review(review, routes, common.get_vault_root(config), args.recognition)
    except (
        content_plan.ContentPlanError,
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        fs_safe.UnsafePathError,
        KeyError,
    ) as exc:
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


def cmd_signed_review(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `signed-review`."""
    try:
        count = signed_move.create_review(conn, config, args.folder, args.report, include=args.include)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protected review failed: {exc}", file=sys.stderr)
        return 1
    print(f"Reviewed {count} protected file(s) and case companion(s); no destinations have been proposed.")
    print(f"Private review report: {args.report}")
    print("Verify case membership and destinations manually; signatures were not validated.")
    return 0


def cmd_signed_apply(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `signed-apply`."""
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
            _refresh_vault_docs(conn, config)
        except (OSError, sqlite3.Error) as exc:
            print(f"Move committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_folder_move(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `folder-move`."""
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
        _refresh_vault_docs(conn, config)
    except (OSError, sqlite3.Error) as exc:
        print(f"Move committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
        return 1
    return 0


def cmd_signed_recover(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `signed-recover`."""
    try:
        state, count = signed_move.recover_pending(conn, config, args.journal, execute=args.execute)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protected recovery failed: {exc}", file=sys.stderr)
        return 1
    action = "restore" if state == "before" else "finalize"
    print(f"{'Completed' if args.execute else 'Dry-run:'} {action} for {count} journaled file(s).")
    if args.execute:
        try:
            _refresh_vault_docs(conn, config)
        except (OSError, sqlite3.Error) as exc:
            print(f"Recovery completed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_signed_flags(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `signed-flags`."""
    try:
        count = signed_move.refresh_protection_flags(conn, config, args.report, execute=args.execute)
    except (signed_move.SignedMoveError, OSError, sqlite3.Error) as exc:
        print(f"Protection flag update failed: {exc}", file=sys.stderr)
        return 1
    print(f"{'Updated' if args.execute else 'Dry-run: would update'} {count} protection flag(s).")
    print("No files or destinations were changed. Signature validity was not checked.")
    if args.execute and count:
        try:
            _refresh_vault_docs(conn, config)
        except (OSError, sqlite3.Error) as exc:
            print(f"Flags committed, but report refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
            return 1
    return 0


def cmd_recover_index(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `recover-index`."""
    try:
        count = index_recovery.recover(conn, config, args.catalog, args.mapping, execute=args.execute)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(f"Index recovery failed: {exc}", file=sys.stderr)
        return 1
    action = "Restored" if args.execute else "Dry-run: would restore"
    print(f"{action} {count} verified index records. No vault files were copied or moved.")
    return 0


def cmd_reconcile_missing(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `reconcile-missing`."""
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


def cmd_remove(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `remove`."""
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
        _refresh_vault_docs(conn, config)
    except (OSError, sqlite3.Error) as exc:
        print(f"File removed and tombstoned, but docs refresh failed: {exc}. Run `./bin/vault docs`.", file=sys.stderr)
        return 1
    return 0


def cmd_source_coverage(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `source-coverage`."""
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
        details = ", ".join(
            f"{name}={summary.counts[name]}" for name in source_coverage.CATEGORIES if summary.counts[name]
        )
        mark = "ok" if summary.deletable else "KEEP"
        print(f"  [{mark}] {summary.folder}: {details}")
    if result.errors:
        print(f"{len(result.errors)} read error(s); the check is incomplete:", file=sys.stderr)
        for error in result.errors[:20]:
            print(f"  {error}", file=sys.stderr)
    print(f"Private report: {result.report_path}")
    print("No files or index records changed.")
    return 0 if not result.errors and counts[source_coverage.NOT_IN_VAULT] == 0 else 2


def cmd_duplicates(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `duplicates`."""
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


def cmd_sync(args: argparse.Namespace, config: common.VaultConfigInput) -> int:
    """Handle `vault sync`."""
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


def cmd_intake(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault intake`."""
    cfg_map = common.ensure_config_dict(config)
    if args.path:
        missing = [str(p) for p in args.path if not p.expanduser().is_dir()]
        if missing:
            print(f"intake: not a folder: {', '.join(missing)}", file=sys.stderr)
            return 1
        cfg_map = {**cfg_map, "inbox_paths": [str(p.expanduser()) for p in args.path]}
    rules = common.load_rules()
    media_filter = common.load_media_filter(config=cfg_map)
    stat = scan_mod.scan_inbox(conn, cfg_map)
    print(f"[inbox] seen={stat.files_seen} new={stat.files_new} updated={stat.files_updated}")
    try:
        result = plan_mod.build_plan(conn, _config_with_dial_override(cfg_map, args.dial), rules, media_filter)
    except OSError as exc:
        print(f"intake: {exc}", file=sys.stderr)
        return 1
    print(
        f"Re-planned: total={result.total_files} needs_llm={result.needs_llm} "
        f"dial_classified={result.dial_classified}"
    )
    return 0


def cmd_status(args: argparse.Namespace, config: common.VaultConfigInput, conn: sqlite3.Connection) -> int:
    """Handle `vault status`."""
    counts = db.count_by_status(conn)
    vault_root = common.get_vault_root(config)
    usage = shutil.disk_usage(vault_root) if vault_root.exists() else None
    audit_csv = common.report_path("audit", "gdrive_audit.csv")
    if getattr(args, "json", False):
        payload = {
            "status_counts": dict(sorted(counts.items())),
            "vault_root": str(vault_root),
            "free_bytes": usage.free if usage is not None else None,
            "gdrive_audit_report_present": audit_csv.exists(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("Status by lifecycle stage:")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    if usage is not None:
        print(f"Free space at {vault_root}: {usage.free / 1e9:.1f} GB")
    print(f"gdrive-audit report present: {audit_csv.exists()}")
    return 0


def cmd_dial_usage(args: argparse.Namespace, config: common.VaultConfigInput) -> int:
    """Handle `vault dial-usage`."""
    try:
        report = args.report
        if report is None:
            report = common.report_path("dial", f"dial_usage_{datetime.now():%Y%m%d_%H%M%S}.json")
            fs_safe.ensure_directory_no_symlink(report.parent)
        ok = dial_usage.create_snapshot(config, report)
        print(f"Report: {report}")
        return 0 if ok else 1
    except (dial_usage.DialUsageError, OSError, ValueError) as exc:
        print(f"dial-usage: {exc}", file=sys.stderr)
        return 1
