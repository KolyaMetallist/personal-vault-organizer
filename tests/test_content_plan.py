"""Tests for routes-driven content-review planning and DIAL retries."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import argparse

from scripts.core import cli, common, content_plan, recognize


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

    def test_retry_replaces_only_failed_items(self) -> None:
        """Only items with `dial_error` are sent again, one worker at a time."""
        (self.vault / "med" / "a.pdf").write_bytes(b"a")
        payload = {"items": [{"path": "med/a.pdf", "dial_error": "429"}, {"path": "med/b.pdf", "dial": {}}]}
        with patch.object(recognize, "recognize_files", return_value=[{"path": "med/a.pdf", "dial": {}}]) as call:
            self.assertEqual(recognize.retry_failed(self.vault, payload, {}), (1, 0))
        self.assertEqual(call.call_args.args[2]["recognition"]["workers"], 1)
        self.assertEqual(payload["items"][0], {"path": "med/a.pdf", "dial": {}})

    def test_content_review_retry_dial_rewrites_sibling_recognition_report(self) -> None:
        """`content-review --retry-dial` updates `<report-stem>-recognition.json` without a new review."""
        (self.vault / "med" / "a.pdf").write_bytes(b"a")
        report = self.base / "review.json"
        recognition = self.base / "review-recognition.json"
        recognition.write_text(json.dumps({"items": [{"path": "med/a.pdf", "dial_error": "429"}]}), encoding="utf-8")
        args = argparse.Namespace(command="content-review", report=str(report), folder=None, recognize=False,
                                  retry_dial=True)
        fixed = [{"path": "med/a.pdf", "dial": {"doc_date": "2024-01-01"}}]
        with patch.object(common, "get_vault_root", return_value=self.vault), \
                patch.object(recognize, "recognize_files", return_value=fixed):
            self.assertEqual(cli.cmd_passport_review(args, {}, None), 0)
        self.assertEqual(json.loads(recognition.read_text(encoding="utf-8"))["items"], fixed)
        self.assertFalse(report.exists())


if __name__ == "__main__":
    unittest.main()
