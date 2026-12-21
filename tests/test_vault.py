"""Unit tests for the personal-vault-organizer core modules.

Exercises the contracts documented for `scripts.core.bundle`, `scripts.core.common`,
`scripts.core.db`, `scripts.core.gdrive_audit`, and `scripts.core.plan`. Every fixture is
built inside a `tempfile.TemporaryDirectory`; no test may read or write real user data.

`bundle`, `gdrive_audit`, and `plan` were authored concurrently by other agents while this
file was written. Every call site below was cross-checked against each module as soon as it
appeared on disk; if any of them changes again afterward, a later verification pass should
re-run this suite and reconcile any mismatch.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts.core import bundle
from scripts.core import common
from scripts.core import db
from scripts.core import gdrive_audit
from scripts.core import plan


def _empty_media_filter() -> dict[str, Any]:
    """Build a `media_filter.yaml`-shaped dict that never flags anything as regular media.

    Returns:
        A fresh dict with every documented key present and every rule list empty.
    """
    return {
        "regular_media_extensions": [],
        "regular_media_filename_patterns": [],
        "regular_media_source_dirs": [],
        "keep_exceptions": {"path_patterns": [], "filename_patterns": []},
    }


def _json_contains_id(node: object, target_id: int) -> bool:
    """Recursively search a parsed JSON structure for a dict with `id == target_id`.

    Args:
        node: A value produced by `json.load` (dict, list, or scalar).
        target_id: Row id to search for.

    Returns:
        True if any nested dict has an `id` key equal to `target_id`.
    """
    if isinstance(node, dict):
        if node.get("id") == target_id:
            return True
        return any(_json_contains_id(value, target_id) for value in node.values())
    if isinstance(node, list):
        return any(_json_contains_id(item, target_id) for item in node)
    return False


class FileBundlingTests(unittest.TestCase):
    """Tests for `scripts.core.bundle.detect_bundles`."""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.root = Path(self._tmp_dir.name)

    def _detect(self) -> dict[Path, Any]:
        """Run `detect_bundles` over this test's directory's direct children.

        `detect_bundles` groups siblings by parent directory, so it must be called
        with one directory's direct children, not an arbitrarily deep file list.

        Returns:
            The mapping `detect_bundles` returns for `self.root`'s direct children.
        """
        return bundle.detect_bundles(list(self.root.iterdir()))

    def test_p7s_with_base_file_is_a_signed_immutable_pair(self) -> None:
        base = self.root / "ruling.html"
        base.write_text("ruling body")
        signature = self.root / "ruling.html.p7s"
        signature.write_bytes(b"signature-bytes")

        bundles = self._detect()
        info = bundles.get(signature)

        self.assertIsNotNone(info)
        self.assertEqual(info.bundle_type, "p7s_pair")
        self.assertTrue(info.is_signed_immutable)
        self.assertIn(base, info.members)

    def test_lone_p7s_without_base_is_still_signed_immutable(self) -> None:
        signature = self.root / "orphan_signature.html.p7s"
        signature.write_bytes(b"signature-bytes")

        bundles = self._detect()
        info = bundles.get(signature)

        self.assertIsNotNone(info)
        self.assertEqual(info.bundle_type, "p7s_pair")
        self.assertTrue(info.is_signed_immutable)
        self.assertEqual(info.members, [signature])

    def test_docx_pdf_shared_stem_is_grouped_but_not_immutable(self) -> None:
        docx = self.root / "contract.docx"
        docx.write_text("docx body")
        pdf = self.root / "contract.pdf"
        pdf.write_text("pdf body")

        bundles = self._detect()
        info = bundles.get(docx)

        self.assertIsNotNone(info)
        self.assertEqual(info.bundle_type, "docx_pdf")
        self.assertFalse(info.is_signed_immutable)
        self.assertIn(pdf, info.members)

    def test_asice_folder_is_opaque_and_signed_immutable(self) -> None:
        asice_dir = self.root / "sample.asice"
        asice_dir.mkdir()
        dummy = asice_dir / "dummy.txt"
        dummy.write_text("internal content")

        bundles = self._detect()
        info = bundles.get(asice_dir)

        self.assertIsNotNone(info)
        self.assertEqual(info.bundle_type, "asice_folder")
        self.assertTrue(info.is_signed_immutable)
        self.assertNotIn(dummy, info.members)
        self.assertNotIn(dummy, bundles)


class DoubleHashingTests(unittest.TestCase):
    """Tests for `scripts.core.common.hash_file_both`."""

    def test_matches_hashlib_direct_computation(self) -> None:
        payload = b"personal-vault-organizer double-hash fixture" * 50
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "payload.bin"
            path.write_bytes(payload)

            sha256_hex, md5_hex = common.hash_file_both(path)

        self.assertEqual(sha256_hex, hashlib.sha256(payload).hexdigest())
        self.assertEqual(md5_hex, hashlib.md5(payload).hexdigest())


class GdriveAuditBucketsTests(unittest.TestCase):
    """Tests for `scripts.core.gdrive_audit.classify_drive_entries`."""

    _SEEDED_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
    _SEEDED_FILE_NAME = "report_final.pdf"

    def test_classify_drive_entries_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            conn = db.connect(Path(tmp_dir) / "vault.db")
            try:
                seeded = db.FileRecord(
                    source_id="work_mac",
                    source_path="/source/report_final.pdf",
                    file_name=self._SEEDED_FILE_NAME,
                    ext="pdf",
                    size_bytes=1234,
                    sha256="a" * 64,
                    md5=self._SEEDED_MD5,
                )
                db.upsert_file_record(conn, seeded)

                exact_dup_entry = {
                    "Name": "cloud_copy.pdf",
                    "Path": "cloud_copy.pdf",
                    "MimeType": "application/pdf",
                    "Size": 1234,
                    "Hashes": {"md5": self._SEEDED_MD5},
                }
                google_native_entry = {
                    "Name": "Packing list",
                    "Path": "Packing list",
                    "MimeType": "application/vnd.google-apps.document",
                    "Size": 0,
                    "Hashes": {},
                }
                name_collision_entry = {
                    "Name": self._SEEDED_FILE_NAME,
                    "Path": self._SEEDED_FILE_NAME,
                    "MimeType": "application/pdf",
                    "Size": 999,
                    "Hashes": {"md5": "0" * 32},
                }
                binary_unique_entry = {
                    "Name": "never_seen_before.zip",
                    "Path": "never_seen_before.zip",
                    "MimeType": "application/zip",
                    "Size": 42,
                    "Hashes": {"md5": "f" * 32},
                }

                classified = gdrive_audit.classify_drive_entries(
                    conn,
                    [exact_dup_entry, google_native_entry, name_collision_entry, binary_unique_entry],
                )

                self.assertIn(exact_dup_entry, classified.exact_dup_local)
                self.assertIn(google_native_entry, classified.google_native_unique)
                self.assertIn(name_collision_entry, classified.name_collision_diff_hash)
                self.assertIn(binary_unique_entry, classified.binary_unique_in_drive)
            finally:
                conn.close()


class RulesApplicationTests(unittest.TestCase):
    """Tests for `scripts.core.plan.classify_file` applying `rules.yaml`-shaped data."""

    def test_matching_path_uses_category_target_and_unmatched_falls_to_quarantine(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "sample_invoices",
                    "patterns": [r"Finance/Invoices/"],
                    "target_rel_path": "02_FINANCE_AND_TAX/06_Receipts_and_Invoices",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        matched = plan.classify_file(
            "/Users/example/Documents/Finance/Invoices/amazon_2023.pdf", "amazon_2023.pdf", rules, media_filter
        )
        unmatched = plan.classify_file("/Users/example/Downloads/42563.pdf", "42563.pdf", rules, media_filter)

        self.assertEqual(matched.target_rel_path, "02_FINANCE_AND_TAX/06_Receipts_and_Invoices")
        self.assertEqual(unmatched.target_rel_path, "99_QUARANTINE_AND_REVIEW")
        self.assertEqual(unmatched.classification_source, "needs_llm")


class SecretFilterTests(unittest.TestCase):
    """Tests for the `never_send_to_llm` / `never_sync_to_onedrive` security-flag contract."""

    def test_classify_file_assigns_security_flags_from_patterns(self) -> None:
        rules = {
            "categories": [],
            "never_send_to_llm": [r"Tax_Keys_Encrypted"],
            "never_sync_to_onedrive": [r"/bank/"],
        }
        media_filter = _empty_media_filter()

        llm_flagged = plan.classify_file(
            "/Users/example/Documents/Tax_Keys_Encrypted.dmg", "Tax_Keys_Encrypted.dmg", rules, media_filter
        )
        onedrive_flagged = plan.classify_file(
            "/Users/example/bank/statement_2023.pdf", "statement_2023.pdf", rules, media_filter
        )
        unflagged = plan.classify_file("/Users/example/Documents/notes.txt", "notes.txt", rules, media_filter)

        self.assertEqual(llm_flagged.security_flag, "never_send_to_llm")
        self.assertEqual(onedrive_flagged.security_flag, "never_sync_to_onedrive")
        self.assertEqual(unflagged.security_flag, "normal")

    def test_build_plan_excludes_never_send_to_llm_rows_from_needs_llm_json(self) -> None:
        rules = {
            "categories": [],
            "never_send_to_llm": [r"SECRET_MARKER_NEVER_SEND"],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {"enabled": False, "base_url": "", "model": "", "keychain_service": "DIAL_API_KEY"},
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                secret_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/bank/SECRET_MARKER_NEVER_SEND_key.p12",
                    file_name="SECRET_MARKER_NEVER_SEND_key.p12",
                    ext="p12",
                    size_bytes=321,
                    sha256="b" * 64,
                    md5="c" * 32,
                )
                secret_id = db.upsert_file_record(conn, secret_record)

                result = plan.build_plan(conn, config, rules, media_filter)

                with Path(result.needs_llm_json).open("r", encoding="utf-8") as fh:
                    needs_llm_data = json.load(fh)
            finally:
                conn.close()

        self.assertFalse(_json_contains_id(needs_llm_data, secret_id))


class DialClassifierTests(unittest.TestCase):
    """Tests for the optional DIAL batch-classification step inside `build_plan`."""

    def test_build_plan_sends_only_non_secret_candidates_to_dial_and_merges_suggestions(self) -> None:
        rules = {
            "categories": [],
            "never_send_to_llm": [r"SECRET_MARKER_NEVER_SEND"],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {
                    "enabled": True,
                    "base_url": "https://dummy-dial-proxy.example.test",
                    "model": "dummy-model",
                    "keychain_service": "DUMMY_DIAL_API_KEY",
                },
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="d" * 64,
                    md5="e" * 32,
                )
                normal_id = db.upsert_file_record(conn, normal_record)

                secret_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/bank/SECRET_MARKER_NEVER_SEND_key.p12",
                    file_name="SECRET_MARKER_NEVER_SEND_key.p12",
                    ext="p12",
                    size_bytes=321,
                    sha256="b" * 64,
                    md5="c" * 32,
                )
                secret_id = db.upsert_file_record(conn, secret_record)

                canned_suggestion = {
                    "id": normal_id,
                    "suggested_target_rel_path": "99_QUARANTINE_AND_REVIEW/Memos",
                    "suggested_category": "memo",
                    "confidence": 0.42,
                    "rationale": "Looks like a personal memo.",
                }
                with patch("scripts.core.plan.dial_api.classify_needs_llm_batch") as mock_classify:
                    mock_classify.return_value = [canned_suggestion]
                    result = plan.build_plan(conn, config, rules, media_filter)

                with Path(result.needs_llm_json).open("r", encoding="utf-8") as fh:
                    needs_llm_data = json.load(fh)
            finally:
                conn.close()

        mock_classify.assert_called_once()
        call_items = mock_classify.call_args[0][0]
        self.assertTrue(_json_contains_id(call_items, normal_id))
        self.assertFalse(_json_contains_id(call_items, secret_id))

        self.assertFalse(_json_contains_id(needs_llm_data, secret_id))
        matching = [item for item in needs_llm_data if item.get("id") == normal_id]
        self.assertEqual(len(matching), 1)
        merged = matching[0]
        self.assertEqual(merged["suggested_target_rel_path"], canned_suggestion["suggested_target_rel_path"])
        self.assertEqual(merged["suggested_category"], canned_suggestion["suggested_category"])
        self.assertEqual(merged["confidence"], canned_suggestion["confidence"])
        self.assertEqual(merged["rationale"], canned_suggestion["rationale"])

    def test_build_plan_continues_when_dial_api_raises(self) -> None:
        rules = {
            "categories": [],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {
                    "enabled": True,
                    "base_url": "https://dummy-dial-proxy.example.test",
                    "model": "dummy-model",
                    "keychain_service": "DUMMY_DIAL_API_KEY",
                },
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="d" * 64,
                    md5="e" * 32,
                )
                normal_id = db.upsert_file_record(conn, normal_record)

                with patch("scripts.core.plan.dial_api.classify_needs_llm_batch") as mock_classify:
                    mock_classify.side_effect = plan.dial_api.DialApiError("simulated failure")
                    result = plan.build_plan(conn, config, rules, media_filter)

                with Path(result.needs_llm_json).open("r", encoding="utf-8") as fh:
                    needs_llm_data = json.load(fh)
            finally:
                conn.close()

        mock_classify.assert_called_once()
        self.assertEqual(result.dial_classified, 0)
        matching = [item for item in needs_llm_data if item.get("id") == normal_id]
        self.assertEqual(len(matching), 1)
        self.assertNotIn("suggested_target_rel_path", matching[0])

    def test_build_plan_skips_dial_when_disabled(self) -> None:
        rules = {
            "categories": [],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {"enabled": False, "base_url": "", "model": "", "keychain_service": "DIAL_API_KEY"},
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="d" * 64,
                    md5="e" * 32,
                )
                db.upsert_file_record(conn, normal_record)

                with patch("scripts.core.plan.dial_api.classify_needs_llm_batch") as mock_classify:
                    result = plan.build_plan(conn, config, rules, media_filter)
            finally:
                conn.close()

        mock_classify.assert_not_called()
        self.assertEqual(result.dial_classified, 0)

    def test_build_plan_continues_when_dial_api_section_is_none(self) -> None:
        """A bare `dial_api:` key (PyYAML parses a blank value as None) must not crash."""
        rules = {
            "categories": [],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": None,
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="d" * 64,
                    md5="e" * 32,
                )
                db.upsert_file_record(conn, normal_record)

                with patch("scripts.core.plan.dial_api.classify_needs_llm_batch") as mock_classify:
                    result = plan.build_plan(conn, config, rules, media_filter)
            finally:
                conn.close()

        mock_classify.assert_not_called()
        self.assertEqual(result.dial_classified, 0)
        self.assertTrue(Path(result.migration_plan_csv).exists())
        self.assertTrue(Path(result.needs_llm_json).exists())
        self.assertTrue(Path(result.taxonomy_diff_yaml).exists())

    def test_build_plan_continues_when_dial_api_base_url_is_missing(self) -> None:
        """`dial_api.enabled=True` with no `base_url` must raise `DialApiError`, not crash."""
        rules = {
            "categories": [],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {
                    "enabled": True,
                    "base_url": None,
                    "model": "dummy-model",
                    "keychain_service": "DUMMY_DIAL_API_KEY",
                },
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="d" * 64,
                    md5="e" * 32,
                )
                db.upsert_file_record(conn, normal_record)

                # Deliberately not mocking `classify_needs_llm_batch` itself: this exercises
                # the real function so it is the `base_url` validation inside `dial_api.py`
                # that turns the malformed config into a `DialApiError` for `build_plan` to catch.
                with patch("scripts.core.dial_api.common.read_keychain_secret", return_value="fake-api-key"):
                    result = plan.build_plan(conn, config, rules, media_filter)
            finally:
                conn.close()

        self.assertEqual(result.dial_classified, 0)
        self.assertTrue(Path(result.migration_plan_csv).exists())
        self.assertTrue(Path(result.needs_llm_json).exists())
        self.assertTrue(Path(result.taxonomy_diff_yaml).exists())

    def test_build_plan_falls_back_to_default_keychain_service_when_blank(self) -> None:
        """A bare `keychain_service:` key (parsed as None) must fall back to the default, not crash."""
        rules = {
            "categories": [],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            vault_root = tmp_root / "MyVault"
            vault_root.mkdir()
            config = {
                "vault_root": str(vault_root),
                "db_path": "_META/vault.db",
                "sources": [],
                "gdrive_legacy": {"rclone_remote": "gdrive_legacy", "include_shared": False},
                "sync_targets": {},
                "dial_api": {
                    "enabled": True,
                    "base_url": "https://dial.example.com",
                    "model": "dummy-model",
                    "keychain_service": None,
                },
            }

            conn = db.connect(tmp_root / "test_vault.db")
            try:
                normal_record = db.FileRecord(
                    source_id="work_mac",
                    source_path="/Users/example/Documents/unsorted_memo.pdf",
                    file_name="unsorted_memo.pdf",
                    ext="pdf",
                    size_bytes=111,
                    sha256="f" * 64,
                    md5="0" * 32,
                )
                db.upsert_file_record(conn, normal_record)

                # Deliberately not mocking `classify_needs_llm_batch` itself: this exercises
                # the real function so it is dial_api.py's own fallback that must turn the
                # blank `keychain_service` value into the default service name before it
                # ever reaches `read_keychain_secret`, instead of passing None through (which
                # would otherwise crash inside `subprocess.run`, not raise `DialApiError`).
                with patch("scripts.core.dial_api.common.read_keychain_secret", return_value=None) as mock_read:
                    result = plan.build_plan(conn, config, rules, media_filter)
            finally:
                conn.close()

        mock_read.assert_called_once_with(plan.dial_api._DEFAULT_KEYCHAIN_SERVICE)
        self.assertEqual(result.dial_classified, 0)
        self.assertTrue(Path(result.migration_plan_csv).exists())
        self.assertTrue(Path(result.needs_llm_json).exists())
        self.assertTrue(Path(result.taxonomy_diff_yaml).exists())


class DatePreservationTests(unittest.TestCase):
    """Tests for `scripts.core.common.get_orig_dates`."""

    def test_returns_parseable_iso_datetimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "memo.txt"
            path.write_text("memo content")

            created_at_orig, modified_at_orig = common.get_orig_dates(path)

        self.assertIsInstance(datetime.fromisoformat(created_at_orig), datetime)
        self.assertIsInstance(datetime.fromisoformat(modified_at_orig), datetime)


if __name__ == "__main__":
    unittest.main()
