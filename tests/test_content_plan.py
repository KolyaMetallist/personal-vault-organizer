"""Tests for routes-driven content-review planning and DIAL retries."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.core import cli, common, content_plan, db, passport_review, recognize
from scripts.core.infra import fs_safe


class ContentPlanTests(unittest.TestCase):
    """Plan moves and renames against a temporary vault."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.vault = self.base / "vault"
        (self.vault / "med" / "labs").mkdir(parents=True)
        self.routes_path = self.base / "routes.yaml"

    def _routes(self, text: str) -> content_plan.RoutesFile:
        self.routes_path.write_text(text, encoding="utf-8")
        return content_plan.load_routes(self.routes_path)

    def test_pairs_share_dated_name_and_collisions_get_suffix(self) -> None:
        """A DOCX/PDF pair gets one DIAL-dated name; an existing target forces `_2`."""
        (self.vault / "med" / "labs" / "2023-05-14_Blood_Test.pdf").write_bytes(b"x")
        routes = self._routes(
            "routes:\n  - name: 'scan'\n    folder: med/labs\n"
            "renames:\n  scan.pdf: Blood_Test\n"
        )
        review = {"entries": [
            {"current_path": "med/inbox/scan.pdf", "date_prefix": None},
            {"current_path": "med/inbox/scan.docx", "date_prefix": None},
            {"current_path": "med/inbox/other.pdf", "date_prefix": None},
        ]}
        recognition = self.base / "rec.json"
        recognition.write_text(json.dumps({"items": [
            {"path": "med/inbox/scan.pdf", "dial": {"doc_date": "2023-05-14"}},
        ]}), encoding="utf-8")
        recognition.chmod(0o600)
        changes = content_plan.plan_review(review, routes, self.vault, recognition)
        self.assertEqual(changes, [
            ("med/inbox/scan.pdf", "med/labs/2023-05-14_Blood_Test_2.pdf"),
            ("med/inbox/scan.docx", "med/labs/2023-05-14_Blood_Test.docx"),
        ])
        self.assertEqual(review["entries"][1]["document_date"], "2023-05-14")
        self.assertIsNone(review["entries"][2]["suggested_folder"])

    def test_pair_members_with_different_prefixes_get_own_document_date(self) -> None:
        """A shared pair date is an override only for the member whose prefix differs."""
        routes = self._routes("renames:\n  IMG_1.HEIC: Parcel_Label\n")
        review = {"entries": [
            {"current_path": "med/IMG_1.HEIC", "date_prefix": "2021-03-27"},
            {"current_path": "med/IMG_1.jpg", "date_prefix": "2021-04-01"},
        ]}
        content_plan.plan_review(review, routes, self.vault)
        heic, jpg = review["entries"]
        self.assertEqual(jpg["suggested_file_name"], "2021-03-27_Parcel_Label.jpg")
        self.assertNotIn("document_date", heic)
        self.assertEqual(jpg["document_date"], "2021-03-27")

    def test_nfd_file_names_match_nfc_rename_and_date_keys(self) -> None:
        """macOS NFD names on disk match NFC keys written in the routes YAML."""
        routes = self._routes("renames:\n  'й.pdf': Notice\ndates:\n  'й.pdf': '2020-01-02'\n")
        review = {"entries": [{"current_path": "med/\u0438\u0306.pdf", "date_prefix": None}]}
        self.assertEqual(content_plan.unknown_renames(review, routes), [])
        changes = content_plan.plan_review(review, routes, self.vault)
        self.assertEqual(changes, [("med/\u0438\u0306.pdf", "med/2020-01-02_Notice.pdf")])

    def test_rejects_pair_split_and_rule_without_condition(self) -> None:
        """Pairs cannot be split across folders, and every rule needs a condition."""
        routes = self._routes("routes:\n  - name: '\\.pdf$'\n    folder: med/labs\n")
        review = {"entries": [{"current_path": "med/a.pdf"}, {"current_path": "med/a.docx"}]}
        with self.assertRaises(content_plan.ContentPlanError):
            content_plan.plan_review(review, routes, self.vault)
        with self.assertRaises(content_plan.ContentPlanError):
            self._routes("routes:\n  - folder: med/labs\n")
        for folder in ("../outside", "med/../../outside", "_META", "med/.hidden"):
            with self.subTest(folder=folder), self.assertRaises(content_plan.ContentPlanError):
                self._routes(f"routes:\n  - name: 'x'\n    folder: '{folder}'\n")

    def test_rename_descriptions_must_be_single_safe_name(self) -> None:
        """Rename descriptions cannot inject path separators, dot names, or control characters."""
        for description in ("../outside", "a/b", "a\\\\b", "..", ".hidden", "bad\\x01name"):
            with self.subTest(description), self.assertRaises(content_plan.ContentPlanError):
                self._routes(f'renames:\n  scan.pdf: "{description}"\n')

    def test_recognition_report_must_be_private_regular_file(self) -> None:
        """Recognition hints are read only from a private file without symlinks."""
        routes = self._routes("renames: {}\n")
        review = {"entries": [{"current_path": "med/a.pdf", "date_prefix": None}]}
        real = self.base / "real.json"
        real.write_text(json.dumps({"items": []}), encoding="utf-8")
        real.chmod(0o644)
        with self.assertRaisesRegex(content_plan.ContentPlanError, "0600"):
            content_plan.plan_review(review, routes, self.vault, real)
        real.chmod(0o600)
        link = self.base / "link.json"
        link.symlink_to(real)
        with self.assertRaises(content_plan.ContentPlanError):
            content_plan.plan_review(review, routes, self.vault, link)
        linked_dir = self.base / "linked"
        linked_dir.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(content_plan.ContentPlanError):
            content_plan.plan_review(review, routes, self.vault, linked_dir / "real.json")

    def test_content_plan_cli_rejects_non_private_or_symlinked_review(self) -> None:
        """`content-plan` refuses review reports that are not private regular files."""
        self._routes("renames: {}\n")
        report = self.base / "review.json"
        report.write_text(json.dumps({"entries": []}), encoding="utf-8")
        link = self.base / "review-link.json"
        link.symlink_to(report)
        cfg = {"vault_root": str(self.vault)}
        for path, mode in ((report, 0o644), (link, 0o600)):
            report.chmod(mode)
            args = cli._build_parser().parse_args(
                ["content-plan", "--report", str(path), "--routes", str(self.routes_path)]
            )
            errors = io.StringIO()
            with self.subTest(path=path.name, mode=oct(mode)), contextlib.redirect_stderr(errors):
                self.assertEqual(cli.cmd_content_plan(args, cfg, sqlite3.connect(":memory:")), 1)
                self.assertIn("Content plan failed", errors.getvalue())

    def _indexed_review(self) -> tuple[sqlite3.Connection, dict[str, str], Path]:
        """Create a private review of one indexed, synthetic vault copy."""
        path = self.vault / "med" / "a.pdf"
        path.write_bytes(b"a")
        conn = db.connect(self.base / "index.db")
        self.addCleanup(conn.close)
        db.upsert_file_record(conn, db.FileRecord(
            source_id="test",
            source_path="/example/a.pdf",
            file_name="a.pdf",
            ext="pdf",
            size_bytes=1,
            sha256=common.sha256_file(path),
            target_rel_path="med",
            target_file_name="a.pdf",
            status="applied",
        ))
        cfg = {"vault_root": str(self.vault)}
        report = self.base / "review.json"
        passport_review.create_review(conn, cfg, "med", report, content_review=True)
        return conn, cfg, report

    def test_retry_replaces_only_failed_items(self) -> None:
        """Only items with `dial_error` are sent again, one worker at a time."""
        conn, config, report = self._indexed_review()
        untouched = {"path": "med/b.pdf", "dial": {}}
        payload = {"items": [{"path": "med/a.pdf", "dial_error": "429"}, untouched]}
        with (
            patch.object(common, "load_rules", return_value={}),
            patch.object(recognize, "recognize_files", return_value=[{"path": "med/a.pdf", "dial": {}}]) as call,
        ):
            self.assertEqual(recognize.retry_failed(conn, config, report, payload), (1, 0))
        self.assertEqual(call.call_args.args[1], [(self.vault.resolve() / "med/a.pdf", True)])
        self.assertEqual(call.call_args.args[2]["recognition"]["workers"], 1)
        self.assertEqual(payload["items"][0], {"path": "med/a.pdf", "dial": {}})
        self.assertIs(payload["items"][1], untouched)

    def test_retry_rechecks_current_index_and_rules(self) -> None:
        """Retry stops before recognition after a new policy blocks the file."""
        conn, config, report = self._indexed_review()
        payload = {"items": [{"path": "med/a.pdf", "dial_error": "429"}]}
        record_id = next(db.iter_all(conn)).id
        for flag, rules in (
            ("never_send_to_llm", {}),
            ("normal", {"never_send_to_llm": [r"^/example/"]}),
            ("normal", {"never_send_to_llm": [r"^med/"]}),
            ("normal", {"categories": [{"security_flag": "never_send_to_llm", "patterns": [r"^/example/"]}]}),
        ):
            with self.subTest(flag=flag, rules=rules):
                db.update_fields(conn, record_id, security_flag=flag)
                with (
                    patch.object(common, "load_rules", return_value=rules),
                    patch.object(recognize, "recognize_files") as call,
                    self.assertRaisesRegex(recognize.RecognitionError, "blocked by never_send_to_llm"),
                ):
                    recognize.retry_failed(conn, config, report, payload)
                call.assert_not_called()
                self.assertEqual(payload["items"][0]["dial_error"], "429")

    def test_retry_refuses_items_not_in_original_review(self) -> None:
        """A failed item must be present in the original content review."""
        conn, config, report = self._indexed_review()
        payload = {"items": [{"path": "med/other.pdf", "dial_error": "429"}]}
        with (
            patch.object(recognize, "recognize_files") as call,
            self.assertRaisesRegex(recognize.RecognitionError, "missing from the content review"),
        ):
            recognize.retry_failed(conn, config, report, payload)
        call.assert_not_called()

    def test_content_review_retry_dial_rewrites_sibling_recognition_report(self) -> None:
        """`content-review --retry-dial` updates `<report-stem>-recognition.json` without a new review."""
        conn, config, report = self._indexed_review()
        before = report.read_bytes()
        recognition = self.base / "review-recognition.json"
        fs_safe.write_new_private_json(recognition, {"items": [{"path": "med/a.pdf", "dial_error": "429"}]})
        args = argparse.Namespace(command="content-review", report=str(report), folder=None, recognize=False,
                                  retry_dial=True)
        fixed = [{"path": "med/a.pdf", "dial": {"doc_date": "2024-01-01"}}]
        with (
            patch.object(common, "load_rules", return_value={}),
            patch.object(recognize, "recognize_files", return_value=fixed),
        ):
            self.assertEqual(cli.cmd_passport_review(args, config, conn), 0)
        self.assertEqual(json.loads(recognition.read_text(encoding="utf-8"))["items"], fixed)
        self.assertEqual(report.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
