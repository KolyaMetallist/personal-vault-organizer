"""Argument parsing and command dispatch for the `vault` CLI.

`bin/vault` is a thin shebang wrapper that calls `main()` here. Every
subcommand loads configuration, opens the database, delegates to the
relevant `scripts.core.*` module, and prints a short human-readable summary.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys

from scripts.core import apply as apply_mod
from scripts.core import catalog
from scripts.core import common
from scripts.core import db
from scripts.core import gdrive_audit
from scripts.core import plan as plan_mod
from scripts.core import scan as scan_mod
from scripts.core import sync as sync_mod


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

    audit_parser = subparsers.add_parser("gdrive-audit", help="Read-only audit of legacy Google Drive.")
    audit_parser.add_argument("--include-shared", action="store_true", help="Include sharedWithMe items.")
    audit_parser.add_argument("--download-unique", action="store_true", help="Download BINARY_UNIQUE_IN_DRIVE files.")

    plan_parser = subparsers.add_parser("plan", help="Build the migration plan and reports.")
    plan_parser.add_argument(
        "--dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force the optional DIAL batch classifier on (--dial) or off (--no-dial) for "
        "this run only, overriding dial_api.enabled from config.",
    )

    apply_parser = subparsers.add_parser("apply", help="Lay files out under the vault root.")
    apply_parser.add_argument("--mode", choices=["clone", "copy"], default="clone")
    apply_parser.add_argument("--execute", action="store_true", help="Without this flag, apply is a dry-run.")

    subparsers.add_parser("docs", help="Generate README.md files and 00_CATALOG_INDEX.html.")

    sync_parser = subparsers.add_parser("sync", help="Sync the vault to a backup target.")
    sync_parser.add_argument("--target", choices=["gdrive", "onedrive", "ext250", "nas"], default=None)
    sync_parser.add_argument("--execute", action="store_true", help="Without this flag, sync is a dry-run.")

    intake_parser = subparsers.add_parser("intake", help="Incrementally scan and plan new inbox files.")
    intake_parser.add_argument(
        "--dial",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Force the optional DIAL batch classifier on (--dial) or off (--no-dial) for "
        "this run only, overriding dial_api.enabled from config.",
    )
    subparsers.add_parser("status", help="Print a summary of the vault database.")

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
    stats = scan_mod.scan_all(conn, config, only_source=args.source)
    for source_id, stat in stats.items():
        print(
            f"[{source_id}] seen={stat.files_seen} new={stat.files_new} "
            f"updated={stat.files_updated} bundles={stat.bundles_detected} errors={len(stat.errors)}"
        )
        for error in stat.errors:
            print(f"  ! {error}", file=sys.stderr)
    return 0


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


def _config_with_dial_override(config: dict, override: bool | None) -> dict:
    """Return `config` with `dial_api.enabled` forced to `override` for one CLI invocation.

    Args:
        config: Loaded configuration.
        override: `True`/`False` to force the DIAL batch classifier on or off for
            this run only, or `None` to leave `dial_api.enabled` as configured.

    Returns:
        `config` unchanged when `override` is None; otherwise a shallow copy with
        `dial_api` also shallow-copied and `enabled` set to `override`, so the
        caller's own config dict is never mutated.
    """
    if override is None:
        return config
    dial_config = dict(config.get("dial_api") or {})
    dial_config["enabled"] = override
    return {**config, "dial_api": dial_config}


def cmd_plan(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault plan`.

    Args:
        args: Parsed CLI arguments; `args.dial` overrides `dial_api.enabled` for
            this run only when it is True or False, or leaves it as configured
            when None.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    rules = common.load_rules()
    media_filter = common.load_media_filter()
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
    return 0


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
    print(f"Generated {readme_count} README.md files")
    print(f"Catalog index: {index_path}")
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
    results = sync_mod.sync_all(config, targets=targets, execute=args.execute)
    for result in results:
        if result.skipped_reason:
            print(f"[{result.target}] skipped: {result.skipped_reason}")
            continue
        verb = "synced" if result.executed else "would sync"
        print(f"[{result.target}] {verb} {result.files_would_transfer} files (log: {result.log_path})")
    return 0


def cmd_intake(args: argparse.Namespace, config: dict, conn: sqlite3.Connection) -> int:
    """Handle `vault intake`: scan inbox-like locations, then re-plan.

    Args:
        args: Parsed CLI arguments; `args.dial` overrides `dial_api.enabled` for
            this run only when it is True or False, or leaves it as configured
            when None.
        config: Loaded configuration.
        conn: Open database connection.

    Returns:
        Process exit code.
    """
    stat = scan_mod.scan_inbox(conn, config)
    print(f"[inbox] seen={stat.files_seen} new={stat.files_new} updated={stat.files_updated}")
    rules = common.load_rules()
    media_filter = common.load_media_filter()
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
    audit_csv = common.get_repo_root() / "reports" / "gdrive_audit.csv"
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
            "plan": cmd_plan,
            "apply": cmd_apply,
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


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
