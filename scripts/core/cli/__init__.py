"""CLI entry point and command dispatch for `personal-vault-organizer`."""

from __future__ import annotations

import sys

from scripts.core.cli import commands
from scripts.core.cli.commands import (
    _config_with_dial_override,
    cmd_apply,
    cmd_content_plan,
    cmd_dial_usage,
    cmd_docs,
    cmd_duplicates,
    cmd_folder_move,
    cmd_gdrive_audit,
    cmd_gdrive_import,
    cmd_init,
    cmd_intake,
    cmd_passport_apply,
    cmd_passport_review,
    cmd_plan,
    cmd_reconcile_missing,
    cmd_recover_index,
    cmd_remove,
    cmd_scan,
    cmd_set_date,
    cmd_signed_apply,
    cmd_signed_flags,
    cmd_signed_recover,
    cmd_signed_review,
    cmd_source_coverage,
    cmd_status,
    cmd_sync,
)
from scripts.core.cli.parser import build_parser as _build_parser
from scripts.core.infra import common, db
from scripts.core.services import catalog
from scripts.core.services import sync as sync_mod

__all__ = [
    "_build_parser",
    "_config_with_dial_override",
    "catalog",
    "cmd_apply",
    "cmd_content_plan",
    "cmd_dial_usage",
    "cmd_docs",
    "cmd_duplicates",
    "cmd_folder_move",
    "cmd_gdrive_audit",
    "cmd_gdrive_import",
    "cmd_init",
    "cmd_intake",
    "cmd_passport_apply",
    "cmd_passport_review",
    "cmd_plan",
    "cmd_reconcile_missing",
    "cmd_recover_index",
    "cmd_remove",
    "cmd_scan",
    "cmd_set_date",
    "cmd_signed_apply",
    "cmd_signed_flags",
    "cmd_signed_recover",
    "cmd_signed_review",
    "cmd_source_coverage",
    "cmd_status",
    "cmd_sync",
    "commands",
    "console_main",
    "main",
    "sync_mod",
]

_DB_HANDLERS = {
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
        config = common.load_vault_config()
    except common.VaultConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.command == "sync":
        return cmd_sync(args, config)
    if args.command == "dial-usage":
        return cmd_dial_usage(args, config)

    try:
        db_path = common.get_db_path(config)
        conn = db.connect(db_path)
    except (common.VaultConfigError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        return _DB_HANDLERS[args.command](args, config, conn)
    except (common.VaultConfigError, common.InsufficientDiskSpaceError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        conn.close()


def console_main() -> int:
    """Run the CLI using the current process arguments."""
    return main(sys.argv[1:])
