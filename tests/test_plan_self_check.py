"""Unit tests extracted from the former `plan._self_check()` helper."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.core import cli
from scripts.core.domain.classify import FALLBACK_TARGET_REL_PATH, classify_file
from scripts.core.domain.schemas import AIProviderConfig, MountSyncTarget, VaultConfig
from scripts.core.infra import common, db
from scripts.core.infra.ai import ai_provider
from scripts.core.services import plan, scan, sync


class PlanSelfCheckTests(unittest.TestCase):
    """Exercise classification, bundle safety, and opaque-folder invariants."""

    def setUp(self) -> None:
        """Build synthetic rules and media-filter fixtures."""
        self.rules = {
            "never_send_to_llm": [r"/secrets/"],
            "never_sync_to_onedrive": [r"/bank/"],
            "categories": [
                {
                    "id": "bank_docs",
                    "patterns": [r"/bank/.*\.pdf$"],
                    "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
                    "media_class": "document",
                },
                {
                    "id": "signing_keys",
                    "patterns": [r"/vault_keys/"],
                    "target_rel_path": "01_IDENTITY_AND_PERSONAL/04_Tax_IDs_and_Keys",
                    "media_class": "document",
                    "security_flag": "never_send_to_llm",
                },
            ],
        }
        self.media_filter = {
            "regular_media_extensions": [".heic", ".jpg", ".mov"],
            "regular_media_filename_patterns": [r"^IMG_\d+"],
            "regular_media_source_dirs": ["Downloads"],
            "document_extensions": [".pdf", ".docx"],
            "system_junk_filename_patterns": [r"^~\$"],
            "keep_exceptions": {
                "path_patterns": [r"/renovation_photos/"],
                "filename_patterns": [],
            },
        }

    def test_classification_rules_and_security_precedence(self) -> None:
        """Verify naming, signature preservation, junk, and security flags."""
        rule_match = classify_file(
            "/Users/x/bank/statement.pdf",
            "statement.pdf",
            self.rules,
            self.media_filter,
            created_at_orig="2023-04-15T10:00:00",
        )
        self.assertEqual(rule_match.classification_source, "rule")
        self.assertEqual(rule_match.target_rel_path, "02_FINANCE_AND_TAX/01_Banks")
        self.assertEqual(rule_match.security_flag, "never_sync_to_onedrive")
        self.assertEqual(rule_match.target_file_name, "2023-04-15_statement.pdf")

        dated = classify_file(
            "/Users/x/bank/2021-01-02_old_statement.pdf",
            "2021-01-02_old_statement.pdf",
            self.rules,
            self.media_filter,
        )
        self.assertEqual(dated.target_file_name, "2021-01-02_old_statement.pdf")

        preserved = classify_file(
            "/Users/x/bank/statement.pdf",
            "statement.pdf",
            self.rules,
            self.media_filter,
            preserve_name=True,
            created_at_orig="2023-04-15T10:00:00",
        )
        self.assertEqual(preserved.target_file_name, "statement.pdf")

        compound = classify_file(
            "/Users/x/bank/complaint.pdf.asice.zip",
            "complaint.pdf.asice.zip",
            self.rules,
            self.media_filter,
            created_at_orig="2023-04-15T10:00:00",
        )
        self.assertEqual(compound.target_file_name, "complaint.pdf.asice.zip")

        doc_in_media = classify_file(
            "/Users/x/Downloads/bank_transfer_01.pdf", "bank_transfer_01.pdf", self.rules, self.media_filter
        )
        self.assertEqual(doc_in_media.classification_source, "needs_llm")

        junk = classify_file("/Users/x/bank/~$statement.docx", "~$statement.docx", self.rules, self.media_filter)
        self.assertEqual(junk.media_class, "system_junk")

        strictest = classify_file("/Users/x/secrets/bank/key.txt", "key.txt", self.rules, self.media_filter)
        self.assertEqual(strictest.security_flag, "never_send_to_llm")
        self.assertEqual(strictest.classification_source, "needs_llm")

        override = classify_file("/Users/x/vault_keys/sign.p12", "sign.p12", self.rules, self.media_filter)
        self.assertEqual(override.security_flag, "never_send_to_llm")
        self.assertEqual(override.classification_source, "rule")
        self.assertEqual(
            classify_file("/Users/x/bank/vault_keys/sign.p12", "sign.p12", self.rules, self.media_filter).security_flag,
            "never_send_to_llm",
        )

        excluded = classify_file("/Users/x/Downloads/IMG_1234.HEIC", "IMG_1234.HEIC", self.rules, self.media_filter)
        self.assertEqual(excluded.classification_source, "excluded_media")
        self.assertIsNone(excluded.target_rel_path)
        self.assertEqual(excluded.media_class, "regular_media")

        kept = classify_file(
            "/Users/x/LABS/renovation_photos/IMG_9999.HEIC", "IMG_9999.HEIC", self.rules, self.media_filter
        )
        self.assertEqual(kept.classification_source, "needs_llm")
        self.assertEqual(kept.target_rel_path, FALLBACK_TARGET_REL_PATH)

        fallback = classify_file("/Users/x/Documents/42563.pdf", "42563.pdf", self.rules, self.media_filter)
        self.assertEqual(fallback.classification_source, "needs_llm")
        self.assertEqual(fallback.confidence, 0.0)
        self.assertEqual(fallback.target_file_name, "42563.pdf")

    def test_bundle_consistency_and_needs_llm_filter(self) -> None:
        """Verify strictest flag propagation and candidate exclusion for bundles."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA_SQL)
        try:
            for index, (status, target, flag) in enumerate(
                (
                    ("excluded_media", None, "normal"),
                    ("planned", "documents", "normal"),
                    ("duplicate", None, "never_send_to_llm"),
                )
            ):
                db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="example",
                        source_path=f"/example/{index}.pdf",
                        file_name=f"{index}.pdf",
                        ext="pdf",
                        size_bytes=1,
                        bundle_id="example-bundle",
                        status=status,
                        target_rel_path=target,
                        security_flag=flag,
                        classification_source="needs_llm",
                    ),
                )
            records = list(db.iter_all(conn))
            self.assertEqual(plan._enforce_bundle_consistency(conn, records), 1)
            self.assertTrue(all(record.security_flag == "never_send_to_llm" for record in records))
            self.assertEqual(records[1].target_rel_path, "documents")
            self.assertEqual(records[1].status, "planned")
            for record in records:
                record.security_flag = "normal"
            records[0].status = "inside_bundle"
            self.assertEqual(plan._needs_llm_candidates(records), [records[1]])
        finally:
            conn.close()

    def test_opaque_folder_superseding_and_duplicate_security(self) -> None:
        """Verify opaque folders stand down child rows and propagate security flags."""
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            opaque = root / "example.asice"
            opaque.mkdir()

            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript(db.SCHEMA_SQL)
            try:
                for source, digest in (
                    (opaque, None),
                    (opaque / "inside.pdf", "inside"),
                    (root / "ordinary.pdf", "shared"),
                    (root / "duplicate.pdf", "shared"),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=str(source),
                            file_name=source.name,
                            ext=source.suffix.lstrip("."),
                            size_bytes=1,
                            sha256=digest,
                            classification_source="needs_llm",
                        ),
                    )
                with patch.object(common, "get_repo_root", return_value=root):
                    result = plan.build_plan(conn, {"dial_api": {"enabled": False}}, {"categories": []}, {})
                rows = list(db.iter_all(conn))
                self.assertEqual({row.status for row in rows}, {"planned", "inside_bundle", "duplicate"})
                self.assertEqual(result.needs_llm, 2)
                self.assertEqual(len(json.loads(result.needs_llm_json.read_text(encoding="utf-8"))), 2)
                proposals = common.load_yaml(result.taxonomy_diff_yaml)["proposals"]
                self.assertEqual(sum(proposal["file_count"] for proposal in proposals), 2)
            finally:
                conn.close()

            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript(db.SCHEMA_SQL)
            try:
                for source, digest, bundle_id in (
                    (opaque, None, "opaque-bundle"),
                    (root / "paired.pdf", None, "opaque-bundle"),
                    (opaque / "secret-inside.pdf", "inside-secret", None),
                    (root / "canonical.pdf", "duplicate-content", None),
                    (root / "secret-duplicate.pdf", "duplicate-content", None),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=str(source),
                            file_name=source.name,
                            ext=source.suffix.lstrip("."),
                            size_bytes=1,
                            sha256=digest,
                            bundle_id=bundle_id,
                        ),
                    )
                with patch.object(common, "get_repo_root", return_value=root):
                    plan.build_plan(conn, {"dial_api": {"enabled": False}}, {"never_send_to_llm": ["secret"]}, {})
                records = {record.file_name: record for record in db.iter_all(conn)}
                self.assertEqual(records["secret-inside.pdf"].status, "inside_bundle")
                self.assertIsNone(records["secret-inside.pdf"].target_rel_path)
                self.assertEqual(records["example.asice"].security_flag, "never_send_to_llm")
                self.assertEqual(records["paired.pdf"].security_flag, "never_send_to_llm")
                self.assertEqual(records["canonical.pdf"].security_flag, "never_send_to_llm")
                self.assertEqual(records["secret-duplicate.pdf"].status, "duplicate")
            finally:
                conn.close()

    def test_vault_config_model_accepted_by_public_apis(self) -> None:
        """Verify `VaultConfig` instances work across infra, AI, and service APIs."""
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            vault_root = root / "vault"
            vault_root.mkdir()
            source_dir = root / "source"
            source_dir.mkdir()
            cfg = VaultConfig(
                vault_root=str(vault_root),
                sources=[{"source_id": "docs", "path": str(source_dir), "enabled": True}],
                ai_api={"provider": "openai_compatible", "enabled": False, "base_url": "https://api.example.com", "model": "m"},
                sync_targets={"missing_mount": {"mount_path": str(root / "unmounted"), "target_root": "Backup"}},
            )
            self.assertEqual(common.get_vault_root(cfg), vault_root.resolve())
            self.assertEqual(common.get_db_path(cfg), vault_root.resolve() / "_META/vault.db")
            self.assertFalse(ai_provider.is_enabled(cfg))
            self.assertEqual(scan.configured_sources(cfg, None), [("docs", source_dir, True)])
            with patch.object(common, "get_repo_root", return_value=root):
                sync_res = sync.sync_target(cfg, "missing_mount", execute=False)
            self.assertEqual(sync_res.skipped_reason, "configured sync disk is not mounted")
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript(db.SCHEMA_SQL)
            try:
                with patch.object(common, "get_repo_root", return_value=root):
                    plan_res = plan.build_plan(conn, cfg, {"categories": []}, {})
                self.assertEqual(plan_res.total_files, 0)
            finally:
                conn.close()

    def test_vault_config_validates_provider_and_legacy_sync_targets(self) -> None:
        config = VaultConfig(
            vault_root="/tmp/vault",
            ai_api={"provider": "openai_compatible"},
            sync_targets={"backup": {"mount_path": "/mnt/backup", "target_root": "Vault"}},
        )
        self.assertIsInstance(config.sync_targets["backup"], MountSyncTarget)
        self.assertEqual(common.ensure_config_dict(config)["sync_targets"]["backup"]["kind"], "mount")
        with self.assertRaises(ValueError):
            AIProviderConfig(provider="diial")
        with self.assertRaises(ValueError):
            VaultConfig(vault_root="/tmp/vault", sync_targets={"backup": {"kind": "unknown"}})

    def test_cli_rejects_invalid_recognition_settings(self) -> None:
        """Malformed recognition overrides fail before a vault command is run."""
        for options in ({"workers": "many"}, {"agent_review_below": 1.2}):
            with self.subTest(options=options):
                errors = io.StringIO()
                config = {"vault_root": "/example/vault", "recognition": options}
                with (
                    patch.object(common, "load_config", return_value=config),
                    patch.object(db, "connect") as connect,
                    contextlib.redirect_stderr(errors),
                ):
                    self.assertEqual(cli.main(["plan"]), 1)
                connect.assert_not_called()
                self.assertIn("Invalid config.local.yaml", errors.getvalue())
                self.assertIn(f"recognition.{next(iter(options))}", errors.getvalue())

    def test_init_and_startup_refuse_database_paths_outside_vault(self) -> None:
        """Invalid paths are rejected before either command opens SQLite."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            vault.mkdir()
            config_dir = root / "config"
            config_dir.mkdir()
            outside = root / "outside.db"
            (vault / "redirect").symlink_to(root, target_is_directory=True)
            (vault / "linked.db").symlink_to(outside)
            for path in (str(outside), "../outside.db", "redirect/outside.db", "linked.db"):
                with self.subTest(path=path):
                    common.dump_yaml({"vault_root": str(vault), "db_path": path}, config_dir / "config.local.yaml")
                    errors = io.StringIO()
                    with (
                        patch.object(common, "get_repo_root", return_value=root),
                        patch.object(db, "connect") as connect,
                        contextlib.redirect_stderr(errors),
                    ):
                        self.assertEqual(cli.main(["init"]), 1)
                        self.assertEqual(cli.main(["status"]), 1)
                    connect.assert_not_called()
                    self.assertIn("db_path", errors.getvalue())
                    self.assertFalse(outside.exists())

    def test_plan_rejects_malformed_rules_and_media_filter(self) -> None:
        """Invalid YAML shapes surface as CLI config errors before planning."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir()
            common.dump_yaml({"vault_root": str(root / "vault")}, config_dir / "config.local.yaml")
            for rules, media, expected in (
                ('categories: "bad"\n', "{}", "Invalid rules.yaml"),
                ("categories: [{patterns: [123]}]\n", "{}", "Invalid rules.yaml"),
                ("categories: [{target_rel_path: '../outside'}]\n", "{}", "Invalid rules.yaml"),
                ("categories: [{target_rel_path: '/abs/path'}]\n", "{}", "Invalid rules.yaml"),
                ('categories: [{target_rel_path: "a\\\\b"}]\n', "{}", "Invalid rules.yaml"),
                ("categories: [{target_rel_path: ''}]\n", "{}", "Invalid rules.yaml"),
                ("categories: [{target_rel_path: '   '}]\n", "{}", "Invalid rules.yaml"),
                ('categories: [{target_rel_path: "a\\nb"}]\n', "{}", "Invalid rules.yaml"),
                ('never_send_to_llm: ["["]\n', "{}", "Invalid rules.yaml"),
                ("false\n", "{}", "Invalid rules.yaml"),
                ("categories: []\n", "regular_media_extensions: jpg\n", "Invalid media_filter.yaml"),
                ("categories: []\n", "keep_exceptions: {path_patterns: [42]}\n", "Invalid media_filter.yaml"),
            ):
                with self.subTest(rules=rules, media=media):
                    (config_dir / "rules.yaml").write_text(rules)
                    (config_dir / "media_filter.yaml").write_text(media)
                    errors = io.StringIO()
                    with (
                        patch.object(common, "get_repo_root", return_value=root),
                        patch.object(plan, "build_plan") as build,
                        contextlib.redirect_stderr(errors),
                    ):
                        self.assertEqual(cli.main(["plan"]), 1)
                    build.assert_not_called()
                    self.assertIn(expected, errors.getvalue())

    def test_status_and_plan_json_output_and_warnings(self) -> None:
        """Verify `--json` emits clean JSON and service warnings are returned, not printed."""
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            vault_root = root / "vault"
            vault_root.mkdir()
            cfg = {"vault_root": str(vault_root), "dial_api": {"enabled": True}}
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript(db.SCHEMA_SQL)
            try:
                db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="docs",
                        source_path=str(root / "mystery.pdf"),
                        file_name="mystery.pdf",
                        ext="pdf",
                        size_bytes=12,
                        sha256="a" * 64,
                    ),
                )
                status_args = cli._build_parser().parse_args(["status", "--json"])
                status_out = io.StringIO()
                with patch.object(common, "get_repo_root", return_value=root), contextlib.redirect_stdout(status_out):
                    self.assertEqual(cli.cmd_status(status_args, cfg, conn), 0)
                status_payload = json.loads(status_out.getvalue())
                self.assertEqual(status_payload["status_counts"], {"scanned": 1})
                self.assertEqual(status_payload["vault_root"], str(vault_root.resolve()))
                self.assertFalse(status_payload["gdrive_audit_report_present"])

                plan_args = cli._build_parser().parse_args(["plan", "--json"])
                plan_out = io.StringIO()
                plan_err = io.StringIO()
                with (
                    patch.object(common, "get_repo_root", return_value=root),
                    patch.object(common, "load_rules", return_value={"categories": []}),
                    patch.object(common, "load_media_filter", return_value={}),
                    contextlib.redirect_stdout(plan_out),
                    contextlib.redirect_stderr(plan_err),
                ):
                    self.assertEqual(cli.cmd_plan(plan_args, cfg, conn), 0)
                plan_payload = json.loads(plan_out.getvalue())
                self.assertEqual(plan_payload["total_files"], 1)
                self.assertEqual(plan_payload["needs_llm"], 1)
                self.assertEqual(len(plan_payload["warnings"]), 1)
                self.assertIn("skipping DIAL batch classification", plan_payload["warnings"][0])
                self.assertEqual(plan_err.getvalue(), "")
            finally:
                conn.close()
