"""Regression tests for planning and OneDrive security boundaries."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from scripts.core import cli, common, db, plan, sync
from scripts.core.domain.schemas import MountSyncTarget, RcloneSyncTarget, SshSyncTarget, VaultConfig
from scripts.core.services import apply


class PlanSecurityRegressionTests(unittest.TestCase):
    """Exercise security propagation and LLM candidate filtering."""

    def test_category_can_raise_but_not_lower_security(self) -> None:
        rules = {
            "never_sync_to_onedrive": ["/bank/"],
            "never_send_to_llm": ["/secret/"],
            "categories": [
                {
                    "patterns": ["/vault_keys/"],
                    "target_rel_path": "keys",
                    "media_class": "document",
                    "security_flag": "never_send_to_llm",
                },
                {
                    "patterns": ["/weak/"],
                    "target_rel_path": "other",
                    "media_class": "document",
                    "security_flag": "never_sync_to_onedrive",
                },
            ],
        }
        raised = plan.classify_file("/Users/x/bank/vault_keys/sign.p12", "sign.p12", rules, {})
        retained = plan.classify_file("/Users/x/secret/weak/a.pdf", "a.pdf", rules, {})
        self.assertEqual(raised.security_flag, "never_send_to_llm")
        self.assertEqual(retained.security_flag, "never_send_to_llm")

    def test_bundle_includes_duplicate_flag_and_skips_excluded_first_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            conn = db.connect(root / "test.db")
            try:
                for name, bundle_id, digest in (
                    ("canonical.pdf", None, "same"),
                    (".DS_Store", "bundle", None),
                    ("public.pdf", "bundle", None),
                    ("secret.pdf", "bundle", "same"),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=f"/example/{name}",
                            file_name=name,
                            ext=Path(name).suffix.lstrip("."),
                            size_bytes=1,
                            sha256=digest,
                            bundle_id=bundle_id,
                        ),
                    )
                rules = {"never_send_to_llm": ["secret"], "categories": []}
                with patch.object(common, "get_repo_root", return_value=root):
                    plan.build_plan(
                        conn, {"dial_api": {"enabled": False}}, rules, {"system_junk_filenames": [".DS_Store"]}
                    )
                members = [record for record in db.iter_all(conn) if record.bundle_id]
            finally:
                conn.close()
        self.assertEqual({member.security_flag for member in members}, {"never_send_to_llm"})
        self.assertEqual(members[1].status, "planned")
        self.assertEqual(members[1].target_rel_path, "99_QUARANTINE_AND_REVIEW")
        self.assertEqual(members[2].status, "duplicate")

    def test_llm_outputs_exclude_duplicate_and_inside_bundle_and_protect_opaque_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            opaque = root / "container.asice"
            opaque.mkdir()
            conn = db.connect(root / "test.db")
            try:
                for path, digest in (
                    (opaque, None),
                    (opaque / "secret.pdf", "child"),
                    (root / "ordinary.pdf", "same"),
                    (root / "duplicate.pdf", "same"),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=str(path),
                            file_name=path.name,
                            ext=path.suffix.lstrip("."),
                            size_bytes=1,
                            sha256=digest,
                            classification_source="needs_llm",
                        ),
                    )
                with (
                    patch.object(common, "get_repo_root", return_value=root),
                    patch.object(plan.dial_api, "is_enabled", return_value=True),
                    patch.object(plan.dial_api, "classify_needs_llm_batch", return_value=[]) as dial,
                ):
                    result = plan.build_plan(conn, {}, {"never_send_to_llm": ["secret"], "categories": []}, {})
                records = list(db.iter_all(conn))
                items = json.loads(result.needs_llm_json.read_text(encoding="utf-8"))
                proposals = common.load_yaml(result.taxonomy_diff_yaml)["proposals"]
            finally:
                conn.close()
        self.assertEqual([record.status for record in records], ["planned", "inside_bundle", "planned", "duplicate"])
        self.assertEqual(records[0].security_flag, "never_send_to_llm")
        self.assertEqual(result.needs_llm, 2)
        self.assertEqual([item["id"] for item in items], [records[2].id])
        sent_fields = ("id", "source_path", "file_name")
        self.assertEqual(dial.call_args.args[0], [{key: item[key] for key in sent_fields} for item in items])
        self.assertEqual(sum(proposal["file_count"] for proposal in proposals), 2)

    def test_children_of_applied_opaque_root_stay_inside_after_source_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            deleted = root / "deleted_source" / "MRI"
            conn = db.connect(root / "test.db")
            try:
                for path, digest in ((deleted, None), (deleted / "A" / "Z01", "child")):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=str(path),
                            file_name=path.name,
                            ext="",
                            size_bytes=1,
                            sha256=digest,
                        ),
                    )
                root_id = next(db.iter_all(conn)).id
                db.update_fields(conn, root_id, status="applied", target_rel_path="04_MEDICAL", target_file_name="MRI")
                with patch.object(common, "get_repo_root", return_value=root):
                    plan.build_plan(conn, {"dial_api": {"enabled": False}}, {"categories": []}, {})
                statuses = [record.status for record in db.iter_all(conn)]
            finally:
                conn.close()
        self.assertEqual(statuses, ["applied", "inside_bundle"])

    def test_security_flows_across_opaque_bundle_and_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            opaque = root / "container.asice"
            opaque.mkdir()
            conn = db.connect(root / "test.db")
            try:
                for path, digest, bundle_id in (
                    (opaque, None, "opaque"),
                    (root / "opaque-sibling.pdf", None, "opaque"),
                    (opaque / "secret.pdf", "secret-child", None),
                    (root / "canonical.pdf", "shared", "other"),
                    (root / "canonical-sibling.pdf", None, "other"),
                    (root / "secret-copy.pdf", "shared", None),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="example",
                            source_path=str(path),
                            file_name=path.name,
                            ext=path.suffix.lstrip("."),
                            size_bytes=1,
                            sha256=digest,
                            bundle_id=bundle_id,
                        ),
                    )
                with patch.object(common, "get_repo_root", return_value=root):
                    plan.build_plan(conn, {}, {"never_send_to_llm": ["secret"]}, {})
                records = {record.file_name: record for record in db.iter_all(conn)}
            finally:
                conn.close()
        self.assertEqual(records["secret.pdf"].status, "inside_bundle")
        self.assertIsNone(records["secret.pdf"].target_rel_path)
        self.assertEqual(records["secret-copy.pdf"].status, "duplicate")
        for name in ("container.asice", "opaque-sibling.pdf", "canonical.pdf", "canonical-sibling.pdf"):
            self.assertEqual(records[name].security_flag, "never_send_to_llm", name)


class SyncSecurityRegressionTests(unittest.TestCase):
    """Exercise generated filters and error propagation without running a sync."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {
            "vault_root": str(self.root),
            "db_path": "vault.db",
            "sync_targets": {
                "onedrive": {
                    "rclone_remote": "remote",
                    "target_root": "vault",
                    "ignore_case": True,
                    "exclude_rules": ["never_sync_to_onedrive", "never_send_to_llm"],
                }
            },
        }
        self.conn = db.connect(self.root / "vault.db")
        self.addCleanup(self.conn.close)

    def _record(self, name: str, flag: str, status: str = "planned", folder: str = "renamed") -> None:
        """Insert a synthetic planned record."""
        db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="example",
                source_path=f"/source/{name}",
                file_name=name,
                ext=None,
                size_bytes=1,
                security_flag=flag,
                status=status,
                target_rel_path=folder,
                target_file_name=name,
            ),
        )

    def test_rclone_transfer_count_uses_final_progress_summary(self) -> None:
        output = (
            "Transferred: 76269 / 76269, 100%\n"
            "Transferred: 332137 / 332137, 100%\n"
        )
        self.assertEqual(sync._parse_rclone_transferred(output), 332137)

    def test_configured_rclone_target_uses_its_source_and_is_opt_in(self) -> None:
        source = self.root / "LABS"
        source.mkdir()
        (source / "archive.zip").write_bytes(b"archive")
        config = {
            **self.config,
            "sync_targets": {
                "archive_copy": {
                    "source_path": str(source),
                    "rclone_remote": "remote",
                    "target_root": "LABS",
                }
            },
        }
        result = sync.SyncResult("archive_copy", False, 0, None, self.root / "sync.log", 0)
        with patch.object(sync, "_run_sync_command", return_value=result) as run:
            sync.sync_target(config, "archive_copy")
        with patch.object(sync, "_log_path_for", return_value=self.root / "sync.log"):
            default_results = sync.sync_all(config)

        run.assert_called_once()
        cmd = run.call_args.args[1]
        self.assertEqual(cmd[:4], ["rclone", "sync", str(source), "remote:LABS"])
        self.assertIn("--dry-run", cmd)
        self.assertEqual(default_results, [])
        args = cli._build_parser().parse_args(["sync", "--target", "archive_copy"])
        self.assertEqual(args.target, "archive_copy")
        config["sync_targets"]["archive_copy"]["include_in_all"] = True
        with patch.object(sync, "_run_sync_command", return_value=result) as included_run:
            included_results = sync.sync_all(config)
        included_run.assert_called_once()
        self.assertEqual([item.target for item in included_results], ["archive_copy"])

    def test_configured_rclone_target_skips_missing_or_empty_source(self) -> None:
        empty_source = self.root / "empty-LABS"
        empty_source.mkdir()
        for source in (self.root / "missing-LABS", empty_source):
            with self.subTest(source=source):
                config = {
                    **self.config,
                    "sync_targets": {
                        "archive_copy": {
                            "source_path": str(source),
                            "rclone_remote": "remote",
                            "target_root": "LABS",
                        }
                    },
                }
                with (
                    patch.object(sync, "_log_path_for", return_value=self.root / "sync.log"),
                    patch.object(sync, "_run_sync_command") as run,
                ):
                    result = sync.sync_target(config, "archive_copy")
                self.assertIsNotNone(result.skipped_reason)
                run.assert_not_called()

    def test_onedrive_uses_actual_paths_and_runs_dry_by_default(self) -> None:
        self._record("renamed [key]*.pdf", "never_send_to_llm")
        self._record("private.asice", "never_sync_to_onedrive", status="applied")
        self._record("public.pdf", "normal")
        captured_cmd: list[str] = []
        captured_filters: list[str] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            captured_cmd.extend(cmd)
            captured_filters.extend(Path(cmd[cmd.index("--exclude-from") + 1]).read_text(encoding="utf-8").splitlines())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch.object(
                sync.common,
                "load_rules",
                return_value={"never_sync_to_onedrive": [r"\.p12$"], "never_send_to_llm": [r"\.p12$", "password"]},
            ),
            patch.object(sync, "_log_path_for", return_value=self.root / "sync.log"),
            patch.object(sync.subprocess, "run", side_effect=fake_run),
        ):
            result = sync.sync_target(self.config, "onedrive")
        self.assertFalse(result.executed)
        self.assertEqual(result.returncode, 0)
        self.assertIn("--dry-run", captured_cmd)
        self.assertIn("--ignore-case", captured_cmd)
        self.assertIn(r"/renamed/renamed \[key\]\*.pdf", captured_filters)
        self.assertIn("/renamed/private.asice/**", captured_filters)
        self.assertIn("**.p12", captured_filters)
        self.assertEqual(captured_filters.count("**.p12"), 1)
        self.assertIn("**password**", captured_filters)
        self.assertNotIn("/renamed/public.pdf", captured_filters)

    def test_missing_database_and_invalid_destination_fail_closed(self) -> None:
        self._record("bad\nname.pdf", "never_send_to_llm")
        with self.assertRaises(sync.SyncSafetyError):
            sync._protected_path_filters(
                self.config, self.config["sync_targets"]["onedrive"]["exclude_rules"]
            )
        with self.assertRaises(sync.SyncSafetyError):
            sync._protected_path_filters(
                {**self.config, "db_path": "missing.db"},
                self.config["sync_targets"]["onedrive"]["exclude_rules"],
            )

    @unittest.skipUnless(shutil.which("rclone"), "rclone is not installed")
    def test_actual_rclone_filters_paths_and_directory_in_dry_run(self) -> None:
        self._record("renamed [key]*.pdf", "never_send_to_llm")
        self._record("private.asice", "never_sync_to_onedrive")
        folder = self.root / "renamed"
        folder.mkdir()
        (folder / "renamed [key]*.pdf").write_text("private", encoding="utf-8")
        (folder / "private.asice").mkdir()
        (folder / "private.asice" / "inside.pdf").write_text("private", encoding="utf-8")
        (folder / "public.pdf").write_text("public", encoding="utf-8")

        with tempfile.TemporaryDirectory() as destination:

            def run_local(target: str, cmd: list[str], execute: bool) -> sync.SyncResult:
                listing = subprocess.run(
                    ["rclone", "lsf", str(self.root), "-R", "--files-only", *cmd[cmd.index("--exclude-from"):]],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("renamed/public.pdf", listing.stdout.splitlines())
                self.assertNotIn("renamed/renamed [key]*.pdf", listing.stdout.splitlines())
                self.assertNotIn("renamed/private.asice/inside.pdf", listing.stdout.splitlines())
                cmd[3] = destination
                completed = subprocess.run(cmd, capture_output=True, text=True, check=True)
                return sync.SyncResult(target, execute, 0, None, self.root / "sync.log", completed.returncode)

            with (
                patch.object(sync.common, "load_rules", return_value={"never_sync_to_onedrive": []}),
                patch.object(sync, "_run_sync_command", side_effect=run_local),
            ):
                result = sync.sync_target(self.config, "onedrive")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.executed)

    def test_nonzero_process_status_reaches_cli(self) -> None:
        completed = subprocess.CompletedProcess(["rclone"], 9, stdout="", stderr="failed")
        with (
            patch.object(sync, "_log_path_for", return_value=self.root / "sync.log"),
            patch.object(sync.subprocess, "run", return_value=completed),
        ):
            result = sync._run_sync_command("gdrive", ["rclone", "sync", "--dry-run"], False)
        self.assertEqual(result.returncode, 9)
        with patch.object(cli.sync_mod, "sync_all", return_value=[result]):
            self.assertEqual(cli.cmd_sync(argparse.Namespace(target="gdrive", execute=False), self.config), 1)

    def test_missing_rules_key_is_not_mislabeled_as_target_configuration(self) -> None:
        with patch.object(sync.common, "load_rules", return_value={}):
            with self.assertRaisesRegex(sync.SyncSafetyError, "rules.yaml.*never_sync_to_onedrive"):
                sync.sync_target(self.config, "onedrive")

    def test_invalid_security_rule_lists_fail_closed(self) -> None:
        for rules in (
            {"never_sync_to_onedrive": None},
            {"never_sync_to_onedrive": [], "never_send_to_llm": None},
            {"never_sync_to_onedrive": [42]},
        ):
            with self.subTest(rules=rules), patch.object(sync.common, "load_rules", return_value=rules):
                with self.assertRaises(sync.SyncSafetyError):
                    sync.sync_target(self.config, "onedrive")

    def test_gdrive_dry_run_does_not_add_onedrive_filters(self) -> None:
        config = {**self.config, "sync_targets": {"gdrive": {"rclone_remote": "remote", "target_root": "vault"}}}
        result = sync.SyncResult("gdrive", False, 0, None, self.root / "sync.log", 0)
        with patch.object(sync, "_run_sync_command", return_value=result) as run:
            sync.sync_target(config, "gdrive")
        cmd = run.call_args.args[1]
        self.assertIn("--dry-run", cmd)
        self.assertNotIn("--ignore-case", cmd)
        self.assertNotIn("--exclude-from", cmd)

    def test_ext250_sync_checks_content_without_preserving_posix_permissions(self) -> None:
        mount_path = self.root / "external"
        mount_path.mkdir()
        config = {
            **self.config,
            "sync_targets": {"ext250": {"mount_path": str(mount_path), "target_root": "PersonalVault_v1"}},
        }
        result = sync.SyncResult("ext250", False, 0, None, self.root / "sync.log", 0)
        with patch.object(sync, "_run_sync_command", return_value=result) as run:
            sync.sync_target(config, "ext250")
        cmd = run.call_args.args[1]
        self.assertIn("--checksum", cmd)
        self.assertIn("--no-perms", cmd)
        self.assertIn("--dry-run", cmd)

    def test_relative_target_root_rejects_unsafe_paths_and_keeps_ssh_absolute(self) -> None:
        """Schema validation and sync dispatch reject unsafe relative target_root values."""
        mount_path = self.root / "external"
        mount_path.mkdir()
        unsafe_values = (
            "/abs/path",
            "/",
            "../escape",
            "a/../b",
            "..",
            ".",
            "./vault",
            "a/./b",
            "a/",
            "a//b",
            r"a\b",
            "   ",
            "vault\nother",
            "vault\x00other",
        )
        targets = (
            ("gdrive", {"rclone_remote": "remote"}, RcloneSyncTarget),
            ("ext250", {"mount_path": str(mount_path)}, MountSyncTarget),
        )
        for target_name, base_cfg, model_cls in targets:
            for valid_root in ("My Drive/PersonalVault_v1", "LABS"):
                parsed = model_cls.model_validate({**base_cfg, "target_root": valid_root})
                self.assertEqual(parsed.target_root, valid_root)

            for bad_root in unsafe_values:
                raw_target = {**base_cfg, "target_root": bad_root}
                with self.subTest(target=target_name, target_root=bad_root):
                    with self.assertRaises(ValidationError):
                        model_cls.model_validate(raw_target)
                    with self.assertRaises(ValidationError):
                        VaultConfig(vault_root=str(self.root), sync_targets={target_name: raw_target})
                    config = {**self.config, "sync_targets": {target_name: raw_target}}
                    with (
                        patch.object(sync, "_log_path_for", return_value=self.root / "sync.log"),
                        patch.object(sync, "_run_sync_command") as run,
                    ):
                        result = sync.sync_target(config, target_name)
                    self.assertIsNotNone(result.skipped_reason)
                    run.assert_not_called()

        ssh = SshSyncTarget(host="nas.example.lan", port=22, user="backup", remote_path="/volume1/Backups/Vault")
        self.assertEqual(ssh.remote_path, "/volume1/Backups/Vault")


class GeneratedOutputSymlinkTests(unittest.TestCase):
    """Generated reports and copied bundles never follow symbolic links."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.outside = self.base / "outside"
        self.outside.mkdir()

    def test_plan_reports_refuse_symlinked_directory_and_file(self) -> None:
        """Plan CSV/YAML writers reject a symlinked report directory or destination file."""
        (self.base / "linked").symlink_to(self.outside, target_is_directory=True)
        writers = {
            "migration_plan.csv": plan._write_migration_plan_csv,
            "needs_content_review.csv": plan._write_content_review_csv,
            "excluded_media.csv": plan._write_excluded_media_csv,
            "taxonomy_diff.yaml": plan._write_taxonomy_diff,
        }
        for name, writer in writers.items():
            with self.subTest(name), self.assertRaises(OSError):
                writer([], self.base / "linked" / name)
        self.assertEqual(list(self.outside.iterdir()), [])

        real = self.base / "real"
        real.mkdir()
        target = self.outside / "target.csv"
        target.write_text("outside", encoding="utf-8")
        (real / "migration_plan.csv").symlink_to(target)
        with self.assertRaises(OSError):
            plan._write_migration_plan_csv([], real / "migration_plan.csv")
        self.assertEqual(target.read_text(encoding="utf-8"), "outside")

        plan._write_content_review_csv([], real / "needs_content_review.csv")
        self.assertEqual((real / "needs_content_review.csv").stat().st_mode & 0o777, 0o600)

    def test_sync_log_refuses_symlinked_log_file(self) -> None:
        """Sync logs are not written through a symlink."""
        target = self.outside / "log.txt"
        target.write_text("outside", encoding="utf-8")
        (self.base / "sync.log").symlink_to(target)
        with self.assertRaises(OSError):
            sync._write_log(self.base / "sync.log", "content")
        self.assertEqual(target.read_text(encoding="utf-8"), "outside")

    def test_folder_bundle_with_symlink_is_not_copied(self) -> None:
        """An opaque bundle containing a symlink is refused without leaving staging files."""
        secret = self.outside / "secret.txt"
        secret.write_text("secret", encoding="utf-8")
        bundle = self.base / "doc.asice"
        (bundle / "META-INF").mkdir(parents=True)
        (bundle / "mimetype").write_text("application/vnd.etsi.asic-e+zip", encoding="utf-8")
        (bundle / "META-INF" / "leak.txt").symlink_to(secret)
        dest = self.base / "vault" / "doc.asice"
        dest.parent.mkdir()
        with self.assertRaises(apply.fs_safe.UnsafePathError):
            apply._copy_folder_bundle(bundle, dest)
        self.assertEqual(list(dest.parent.iterdir()), [])

        symlinked_root = self.base / "linked.asice"
        symlinked_root.symlink_to(bundle, target_is_directory=True)
        with self.assertRaises(apply.fs_safe.UnsafePathError):
            apply._copy_folder_bundle(symlinked_root, dest)
        self.assertEqual(list(dest.parent.iterdir()), [])

        (bundle / "META-INF" / "leak.txt").unlink()
        (bundle / "META-INF").chmod(0o555)
        self.addCleanup((bundle / "META-INF").chmod, 0o755)
        existing = self.base / "vault" / "existing.asice"
        existing.write_text("keep me", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            apply._copy_folder_bundle(bundle, existing)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me")
        self.assertEqual([item.name for item in dest.parent.iterdir()], ["existing.asice"])

        existing.unlink()
        apply._copy_folder_bundle(bundle, dest)
        self.assertTrue((dest / "mimetype").is_file())
        self.assertEqual([item.name for item in dest.parent.iterdir()], ["doc.asice"])
        self.addCleanup((dest / "META-INF").chmod, 0o755)

    def test_ordinary_file_copy_stages_verifies_and_publishes_exclusively(self) -> None:
        """Ordinary copies reject concurrent destinations and leave nothing on hash mismatch."""
        source = self.base / "source.txt"
        source.write_bytes(b"real content")
        digest = hashlib.sha256(b"real content").hexdigest()
        dest_dir = self.base / "vault_files"
        dest_dir.mkdir()
        dest = dest_dir / "source.txt"
        row = db.FileRecord(
            source_id="work",
            source_path=str(source),
            file_name=source.name,
            ext="txt",
            size_bytes=len(b"real content"),
            sha256=digest,
        )

        # Hash mismatch must leave neither `dest` nor any staging directory behind.
        bad_row = db.FileRecord(**{**row.__dict__, "sha256": "0" * 64})
        notes: list[str] = []
        self.assertFalse(apply._copy_ordinary_file(bad_row, dest, "copy", notes))
        self.assertTrue(any("integrity mismatch" in note for note in notes))
        self.assertEqual(list(dest_dir.iterdir()), [])

        # Concurrent file created at `dest` must survive both copy and clone modes.
        dest.write_bytes(b"concurrent")
        for mode in ("copy", "clone"):
            with self.subTest(mode=mode):
                with self.assertRaises(FileExistsError):
                    apply._copy_ordinary_file(row, dest, mode, [])
                self.assertEqual(dest.read_bytes(), b"concurrent")
                self.assertEqual([item.name for item in dest_dir.iterdir()], ["source.txt"])

        # Clean destination publishes the verified file and removes staging directory.
        dest.unlink()
        self.assertTrue(apply._copy_ordinary_file(row, dest, "copy", []))
        self.assertEqual(dest.read_bytes(), b"real content")
        self.assertEqual([item.name for item in dest_dir.iterdir()], ["source.txt"])


class RclonePasswordCommandTests(unittest.TestCase):
    """Keep the rclone config password in the Keychain, out of process memory and logs."""

    def test_keychain_entry_becomes_password_command_for_gdrive_sync(self) -> None:
        config = {
            "vault_root": "/tmp/vault",
            "rclone": {"password_keychain_service": "shell.RCLONE_CONFIG_PASS", "password_keychain_account": "shell"},
            "sync_targets": {"gdrive": {"rclone_remote": "remote", "target_root": "Vault"}},
        }
        with patch.object(sync, "_run_sync_command", side_effect=lambda target, cmd, execute: cmd):
            cmd = sync.sync_target(config, "gdrive")
        expected = "security find-generic-password -a shell -s shell.RCLONE_CONFIG_PASS -w"
        self.assertEqual(cmd[cmd.index("--password-command") + 1], expected)
        self.assertIn("--dry-run", cmd)

    def test_missing_section_adds_nothing_and_unsafe_names_are_rejected(self) -> None:
        self.assertEqual(common.rclone_password_args({}), [])
        for bad in ("name with space", "a;rm -rf ~", '"quoted"'):
            with self.assertRaises(common.VaultConfigError):
                common.rclone_password_args({"rclone": {"password_keychain_service": bad}})


if __name__ == "__main__":
    unittest.main()
