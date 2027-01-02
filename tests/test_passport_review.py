"""Tests for the local-only passport review workflow."""

from __future__ import annotations

import argparse
import contextlib
import copy
import csv
import io
import json
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from scripts.core import apply, bundle, catalog, cli, common, db, index_recovery, passport_review, plan


class PassportReviewTests(unittest.TestCase):
    """Exercise proposal generation without accessing a real vault."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.vault = self.base / "vault"
        self.folder = self.vault / "identity" / "passport"
        self.folder.mkdir(parents=True)
        self.conn = db.connect(self.base / "test.db")
        self.addCleanup(self.conn.close)
        self.config = {"vault_root": str(self.vault)}

    def _record(self, path: Path, *, signed: bool = False) -> None:
        """Insert a test record for a vault copy."""
        source = self.base / "originals" / path.name
        record = db.FileRecord(
            source_id="test",
            source_path=str(source),
            file_name=path.name,
            ext=path.suffix,
            size_bytes=path.stat().st_size,
            sha256=common.sha256_file(path),
            is_signed_immutable=signed,
            target_rel_path=str(path.parent.relative_to(self.vault)),
            target_file_name=path.name,
            status="applied",
        )
        db.upsert_file_record(self.conn, record)

    def _document_pair(self) -> list[Path]:
        """Create an indexed unsigned DOCX/PDF pair and its source originals."""
        originals = self.base / "originals"
        originals.mkdir(exist_ok=True)
        paths = [self.folder / "2024-01-02_Application.docx", self.folder / "2024-01-02_Application.pdf"]
        for path in paths:
            path.write_bytes(path.suffix.encode())
            (originals / path.name).write_bytes(path.read_bytes())
            self._record(path)
        for record in list(db.iter_all(self.conn)):
            db.update_fields(self.conn, record.id, bundle_id="document-pair")
        return paths

    def test_creates_review_without_changing_copies_or_database(self) -> None:
        """Detected pages produce review-only names; unknown pages remain unnamed."""
        first = self.folder / "2022-03-14_IMG_01.jpeg"
        second = self.folder / "2022-03-14_IMG_02.jpeg"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        self._record(first)
        self._record(second)
        result = [
            {"path": str(first), "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": []}]},
            {"path": str(second), "pages": [{"kind": "unknown", "pageNumbers": [], "issueYears": []}]},
        ]
        report = self.base / "report.json"
        with patch.object(passport_review, "_recognize", return_value=result):
            counts = passport_review.create_review(self.conn, self.config, "identity/passport", report)
        self.assertEqual(counts, (2, 1, 0))
        entries = json.loads(report.read_text())["entries"]
        self.assertEqual(entries[0]["suggested_file_name"], "2022-03-14_Identity_page.jpeg")
        self.assertIsNone(entries[1]["suggested_file_name"])
        self.assertTrue(all(entry["requires_review"] for entry in entries))
        self.assertEqual(first.read_bytes(), b"first")
        self.assertEqual(second.read_bytes(), b"second")
        self.assertEqual(db.count_by_status(self.conn)["applied"], 2)
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)

    def test_omits_opaque_source_stems_and_keeps_meaningful_names(self) -> None:
        """Camera and scanner identifiers are dropped, while useful labels survive."""
        pages = [{"kind": "cover_or_identity_page", "pageNumbers": [], "issueYears": []}]
        self.assertEqual(
            passport_review._suggest_name("2022-03-13_IMG_6193.jpeg", pages),
            "2022-03-13_Cover_or_identity_page.jpeg",
        )
        self.assertEqual(
            passport_review._suggest_name("2022-03-13_TravelPassport.pdf", pages),
            "2022-03-13_Cover_or_identity_page__TravelPassport.pdf",
        )
        self.assertEqual(
            passport_review._suggest_name("2015-10-22_Cover_or_identity_page_01.jpg", pages),
            "2015-10-22_Cover_or_identity_page_01.jpg",
        )
        self.assertEqual(
            passport_review._suggest_name(
                "2015-10-22_Identity_page__MyPass.jpg",
                [{"kind": "identity_page", "pageNumbers": [], "issueYears": []}],
            ),
            "2015-10-22_Identity_page__MyPass.jpg",
        )

    def test_disambiguates_identical_suggestions(self) -> None:
        """Repeated scans with the same date and page type get unique proposals."""
        paths = [self.folder / f"2022-03-14_IMG_{number}.jpeg" for number in (1, 2)]
        for path in paths:
            path.write_bytes(path.name.encode())
            self._record(path)
        result = [
            {"path": str(path), "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": []}]}
            for path in paths
        ]
        report = self.base / "unique-report.json"
        with patch.object(passport_review, "_recognize", return_value=result):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        names = [entry["suggested_file_name"] for entry in json.loads(report.read_text())["entries"]]
        self.assertEqual(names, ["2022-03-14_Identity_page_01.jpeg", "2022-03-14_Identity_page_02.jpeg"])

    def test_signed_and_unindexed_files_are_not_proposed(self) -> None:
        """Signed and unindexed copies are reported without a proposed rename."""
        signed = self.folder / "signed.jpg"
        unknown = self.folder / "unknown.jpg"
        signed.write_bytes(b"signed")
        unknown.write_bytes(b"unknown")
        self._record(signed, signed=True)
        result = [{"path": str(unknown), "pages": [{"kind": "identity_page", "pageNumbers": []}]}]
        with patch.object(passport_review, "_recognize", return_value=result) as recognize:
            counts = passport_review.create_review(self.conn, self.config, "identity/passport", self.base / "out.json")
        recognize.assert_called_once_with([unknown])
        self.assertEqual(counts, (2, 0, 2))

    def test_apply_leaves_ocr_errors_and_unindexed_files_untouched(self) -> None:
        """Only successful entries are renamed and included in the applied mapping."""
        good = self.folder / "IMG_1.jpg"
        unreadable = self.folder / "IMG_2.jpg"
        unindexed = self.folder / "note.txt"
        for path in (good, unreadable, unindexed):
            path.write_bytes(path.name.encode())
        self._record(good)
        self._record(unreadable)
        records = {record.file_name: record.id for record in db.iter_all(self.conn)}
        report = self.base / "review.json"
        result = [
            {"path": str(good), "pages": [{"kind": "identity_page"}]},
            {"path": str(unreadable), "error": "Could not read image"},
        ]
        with patch.object(passport_review, "_recognize", return_value=result):
            self.assertEqual(passport_review.create_review(self.conn, self.config, "identity/passport", report), (3, 1, 2))
        data = json.loads(report.read_text())
        self.assertEqual(data["entries"][1]["error"], "Could not read image")
        self.assertIsNone(data["entries"][2]["record_id"])
        self.assertEqual(passport_review.apply_review(self.conn, self.config, report, execute=True), (1, 0))
        self.assertTrue(unindexed.is_file())
        self.assertTrue(unreadable.is_file())
        self.assertEqual(db.get_by_id(self.conn, records[unreadable.name]).target_file_name, unreadable.name)
        applied = json.loads((self.base / "review-applied.json").read_text())
        self.assertEqual([entry["record_id"] for entry in applied["entries"]], [records[good.name]])

    def test_apply_refuses_folder_rename_that_would_move_review_errors(self) -> None:
        """A folder rename cannot bypass the per-file error guard."""
        path = self.folder / "unsupported.txt"
        path.write_bytes(b"untouched")
        report = self.base / "review.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", report)
        data = json.loads(report.read_text())
        data["folders"][0]["suggested_folder_name"] = "New_name"
        report.write_text(json.dumps(data))
        with self.assertRaisesRegex(passport_review.PassportReviewError, "file with a review error"):
            passport_review.apply_review(self.conn, self.config, report, execute=True)
        self.assertEqual(path.read_bytes(), b"untouched")

    def test_content_review_excludes_legacy_unmarked_signed_adoc(self) -> None:
        """ADOC archives are excluded even when an older index did not flag them."""
        signed = self.folder / "signed.adoc"
        with zipfile.ZipFile(signed, "w") as file:
            file.writestr("META-INF/signatures.xml", b"fixture")
        ordinary = self.folder / "letter.pdf"
        ordinary.write_bytes(b"letter")
        self._record(signed)
        self._record(ordinary)
        report = self.base / "content.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", report, content_review=True)
        entries = json.loads(report.read_text())["entries"]
        self.assertEqual([Path(entry["current_path"]).name for entry in entries], ["letter.pdf"])

    def test_content_review_accepts_inbox_source_but_not_a_self_sourced_vault_file(self) -> None:
        """A copy whose original sits in the vault inbox is reviewable; a file that is its own source is not."""
        inbox = self.vault / "00_INBOX"
        inbox.mkdir()
        for name, source_dir in (("from_inbox.html", inbox), ("self_sourced.pdf", self.folder)):
            copy_path = self.folder / name
            copy_path.write_bytes(name.encode())
            if source_dir is inbox:
                (inbox / name).write_bytes(name.encode())
            db.upsert_file_record(self.conn, db.FileRecord(
                source_id="inbox",
                source_path=str(source_dir / name),
                file_name=name,
                ext=copy_path.suffix,
                size_bytes=copy_path.stat().st_size,
                sha256=common.sha256_file(copy_path),
                target_rel_path="identity/passport",
                target_file_name=name,
                status="applied",
            ))
        report = self.base / "content.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", report, content_review=True)
        entries = json.loads(report.read_text())["entries"]
        self.assertEqual([Path(entry["current_path"]).name for entry in entries], ["from_inbox.html"])

    def test_stale_content_review_rejects_new_signed_adoc(self) -> None:
        """A stale manifest cannot apply to a file that became a signed container."""
        path = self.folder / "letter.adoc"
        path.write_text("= Plain AsciiDoc\n")
        self._record(path)
        report = self.base / "content.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", report, content_review=True)
        with zipfile.ZipFile(path, "w") as file:
            file.writestr("META-INF/signatures.xml", b"fixture")
        with self.assertRaisesRegex(passport_review.PassportReviewError, "Signed ADOC"):
            passport_review.apply_review(self.conn, self.config, report)

    def test_content_review_excludes_pdf_signature_markers_and_its_pair(self) -> None:
        """A PDF with signature markers and its paired DOCX are not proposed."""
        docx, pdf = self._document_pair()
        pdf.write_bytes(b"%PDF-1.7\n/ByteRange [0 1 2 3]\n")
        record = next(record for record in db.iter_all(self.conn) if record.file_name == pdf.name)
        db.update_fields(self.conn, record.id, sha256=common.sha256_file(pdf))
        ordinary = self.folder / "ordinary.pdf"
        ordinary.write_bytes(b"%PDF-1.7\nordinary document")
        self._record(ordinary)
        report = self.base / "content.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", report, content_review=True)
        entries = json.loads(report.read_text())["entries"]
        self.assertEqual([Path(entry["current_path"]).name for entry in entries], [ordinary.name])
        self.assertTrue(docx.exists())

    def test_stale_content_review_rejects_pdf_signature_markers(self) -> None:
        """Older manifests cannot apply even unchanged PDFs with signature markers."""
        path = self.folder / "letter.pdf"
        path.write_bytes(b"%PDF-1.7\n/Type /Sig\n")
        self._record(path)
        report = self.base / "content.json"
        with patch.object(bundle, "has_pdf_signature_markers", return_value=False):
            passport_review.create_review(self.conn, self.config, "identity/passport", report, content_review=True)
        with self.assertRaisesRegex(passport_review.PassportReviewError, "PDF signature markers"):
            passport_review.apply_review(self.conn, self.config, report)

    def test_passport_review_does_not_ocr_pdf_with_signature_markers(self) -> None:
        """Potentially signed PDF files are not passed to passport OCR."""
        path = self.folder / "passport.pdf"
        path.write_bytes(b"%PDF-1.7\n/FT /Sig\n")
        self._record(path)
        with patch.object(passport_review, "_recognize") as recognize:
            counts = passport_review.create_review(self.conn, self.config, "identity/passport", self.base / "out.json")
        recognize.assert_not_called()
        self.assertEqual(counts, (1, 0, 1))

    def test_rejects_escape_and_existing_report(self) -> None:
        """Unsafe scopes and existing reports are never overwritten."""
        report = self.base / "report.json"
        report.write_text("existing")
        with self.assertRaises(passport_review.PassportReviewError):
            passport_review.create_review(self.conn, self.config, "../other", self.base / "other.json")
        with self.assertRaises(passport_review.PassportReviewError):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        self.assertEqual(report.read_text(), "existing")

    def test_folder_year_is_only_taken_from_identity_page(self) -> None:
        """A visa issue year must not become the passport issue year."""
        folder = self.folder / "International_Passport_3"
        folder.mkdir()
        identity = folder / "identity.jpg"
        visa = folder / "visa.jpg"
        identity.write_bytes(b"identity")
        visa.write_bytes(b"visa")
        self._record(identity)
        self._record(visa)
        recognized = [
            {"path": str(identity), "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": [2017]}]},
            {"path": str(visa), "pages": [{"kind": "visa", "pageNumbers": [], "issueYears": [2020]}]},
        ]
        report = self.base / "folder-review.json"
        with patch.object(passport_review, "_recognize", return_value=recognized):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        folder_result = json.loads(report.read_text())["folders"][0]
        self.assertEqual(folder_result["possible_issue_years"], [2017])
        self.assertEqual(folder_result["suggested_folder_name"], "International_Passport_3_2017")
        self.assertTrue(folder_result["requires_review"])

    def test_legacy_folder_label_comes_from_local_config(self) -> None:
        """A configured legacy folder maps to its canonical passport label."""
        self.config["passport_review"] = {"legacy_folders": {"OldScans": "International_Passport_1"}}
        folder = self.folder / "OldScans"
        folder.mkdir()
        identity = folder / "identity.jpg"
        identity.write_bytes(b"identity")
        self._record(identity)
        recognized = [{
            "path": str(identity),
            "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": [2004]}],
        }]
        report = self.base / "legacy-folder-review.json"
        with patch.object(passport_review, "_recognize", return_value=recognized):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        folder_result = json.loads(report.read_text())["folders"][0]
        self.assertEqual(folder_result["suggested_folder_name"], "International_Passport_1_2004")

    def test_rejects_malformed_legacy_folder_config(self) -> None:
        """Configured legacy labels must map to a canonical folder without a year."""
        self.config["passport_review"] = {"legacy_folders": {"OldScans": "International_Passport_1_2004"}}
        with self.assertRaises(passport_review.PassportReviewError):
            passport_review.create_review(self.conn, self.config, "identity/passport", self.base / "bad.json")

    def test_apply_review_renames_only_vault_copy_and_updates_index(self) -> None:
        """Applying a private report preserves source originals and updates indexed paths."""
        copied = self.folder / "2022-03-14_IMG_01.jpeg"
        copied.write_bytes(b"vault copy")
        self._record(copied)
        original = self.base / "originals" / copied.name
        original.parent.mkdir()
        original.write_bytes(b"source original")
        record = next(db.iter_all(self.conn, status="applied"))
        report = self.base / "apply-report.json"
        report.write_text(json.dumps({
            "version": 1,
            "folder": "identity/passport",
            "folders": [{
                "current_path": "identity/passport",
                "suggested_folder_name": "International_Passport_1_2004",
                "possible_issue_years": [2004],
                "requires_review": True,
            }],
            "entries": [{
                "current_path": "identity/passport/2022-03-14_IMG_01.jpeg",
                "sha256": common.sha256_file(copied),
                "record_id": record.id,
                "suggested_file_name": "2022-03-14_Identity_page.jpeg",
                "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": [2004]}],
                "error": None,
                "requires_review": True,
            }],
        }))
        report.chmod(0o600)

        self.assertEqual(passport_review.apply_review(self.conn, self.config, report), (1, 1))
        self.assertTrue(copied.is_file())
        self.assertEqual(db.get_by_id(self.conn, record.id).target_file_name, copied.name)

        self.assertEqual(passport_review.apply_review(self.conn, self.config, report, execute=True), (1, 1))
        renamed = self.vault / "identity" / "International_Passport_1_2004" / "2022-03-14_Identity_page.jpeg"
        self.assertEqual(renamed.read_bytes(), b"vault copy")
        self.assertFalse(copied.exists())
        self.assertEqual(original.read_bytes(), b"source original")
        updated = db.get_by_id(self.conn, record.id)
        self.assertEqual(updated.target_rel_path, "identity/International_Passport_1_2004")
        self.assertEqual(updated.target_file_name, renamed.name)
        self.assertEqual(updated.source_path, str(original))
        applied_report = self.base / "apply-report-applied.json"
        self.assertEqual(applied_report.stat().st_mode & 0o777, 0o600)
        applied_data = json.loads(applied_report.read_text())
        self.assertTrue(applied_data["applied"])
        self.assertEqual(
            applied_data["entries"][0]["applied_path"],
            "identity/International_Passport_1_2004/2022-03-14_Identity_page.jpeg",
        )
        self.assertEqual(
            applied_data["entries"][0]["current_path"],
            "identity/passport/2022-03-14_IMG_01.jpeg",
        )
        with self.assertRaisesRegex(passport_review.PassportReviewError, "already been applied"):
            passport_review.apply_review(self.conn, self.config, applied_report, execute=True)

    def test_existing_passport_folder_year_uses_reviewed_identity_year(self) -> None:
        """A renamed folder with a corrected issue year gets the same canonical folder."""
        folder = self.folder / "Domestic_Passport_2_2001"
        folder.mkdir()
        identity = folder / "2015-10-22_Identity_page.jpg"
        identity.write_bytes(b"identity page")
        self._record(identity)
        recognized = [{
            "path": str(identity),
            "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": [2015]}],
        }]
        report = self.base / "corrected-year-review.json"
        with patch.object(passport_review, "_recognize", return_value=recognized):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        folder_result = json.loads(report.read_text())["folders"][0]
        self.assertEqual(folder_result["suggested_folder_name"], "Domestic_Passport_2_2015")

    def test_existing_folder_year_is_preserved_when_ocr_finds_no_year(self) -> None:
        """A missing OCR year does not erase the existing passport issue-year label."""
        folder = self.folder / "Domestic_Passport_2_2001"
        folder.mkdir()
        identity = folder / "identity.jpg"
        identity.write_bytes(b"identity")
        self._record(identity)
        recognized = [{
            "path": str(identity),
            "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": []}],
        }]
        report = self.base / "preserved-year-review.json"
        with patch.object(passport_review, "_recognize", return_value=recognized):
            passport_review.create_review(self.conn, self.config, "identity/passport", report)
        folder_result = json.loads(report.read_text())["folders"][0]
        self.assertEqual(folder_result["suggested_folder_name"], "Domestic_Passport_2_2001")

    def test_apply_keeps_unrecognized_file_name_unchanged(self) -> None:
        """A missing naming proposal is an explicit no-rename, not an apply failure."""
        recognized = self.folder / "IMG_01.jpg"
        unrecognized = self.folder / "existing-name.jpg"
        recognized.write_bytes(b"identity")
        unrecognized.write_bytes(b"unknown")
        self._record(recognized)
        self._record(unrecognized)
        records = {record.file_name: record for record in db.iter_all(self.conn, status="applied")}
        report = self.base / "partial-review.json"
        report.write_text(json.dumps({
            "version": 1,
            "folder": "identity/passport",
            "folders": [{
                "current_path": "identity/passport",
                "suggested_folder_name": "Domestic_Passport_2_2015",
                "possible_issue_years": [2015],
                "requires_review": True,
            }],
            "entries": [
                {
                    "current_path": f"identity/passport/{recognized.name}",
                    "sha256": common.sha256_file(recognized),
                    "record_id": records[recognized.name].id,
                    "suggested_file_name": "2015-10-22_Identity_page.jpg",
                    "pages": [{"kind": "identity_page", "pageNumbers": [], "issueYears": [2015]}],
                    "error": None,
                    "requires_review": True,
                },
                {
                    "current_path": f"identity/passport/{unrecognized.name}",
                    "sha256": common.sha256_file(unrecognized),
                    "record_id": records[unrecognized.name].id,
                    "suggested_file_name": None,
                    "pages": [{"kind": "unknown", "pageNumbers": [], "issueYears": []}],
                    "error": None,
                    "requires_review": True,
                },
            ],
        }))
        report.chmod(0o600)

        self.assertEqual(passport_review.apply_review(self.conn, self.config, report, execute=True), (1, 1))
        target = self.vault / "identity" / "Domestic_Passport_2_2015"
        self.assertTrue((target / "2015-10-22_Identity_page.jpg").is_file())
        self.assertEqual((target / unrecognized.name).read_bytes(), b"unknown")

    def test_passport_apply_refreshes_generated_documentation(self) -> None:
        """The CLI refreshes vault README files and catalog after a successful apply."""
        report = self.base / "review.json"
        catalog_path = self.vault / "00_CATALOG_INDEX.html"
        with (
            patch.object(passport_review, "apply_review", return_value=(1, 1)),
            patch("scripts.core.cli.catalog.generate_readmes", return_value=3) as generate_readmes,
            patch("scripts.core.cli.catalog.generate_catalog_index", return_value=catalog_path) as generate_catalog,
            patch.object(common, "get_repo_root", return_value=self.base),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = cli.cmd_passport_apply(
                argparse.Namespace(report=str(report), execute=True), self.config, self.conn
            )
        self.assertEqual(result, 0)
        generate_readmes.assert_called_once_with(self.conn, self.config)
        generate_catalog.assert_called_once_with(self.conn, self.config)
        self.assertIn("review-applied.json", output.getvalue())

    def test_content_rename_restores_missing_extension_only_for_matching_magic(self) -> None:
        """A suffix-less PDF may gain `.pdf`; other content cannot change its extension."""
        pdf = self.folder / "2024-04-09_scan_080424"
        pdf.write_bytes(b"%PDF-1.4 report")
        self._record(pdf)
        text = self.folder / "2024-04-09_notes"
        text.write_bytes(b"plain notes")
        self._record(text)
        review = self.base / "extension.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            name = Path(entry["current_path"]).name
            entry["suggested_file_name"] = "2024-04-09_ENT_Report.pdf" if name == pdf.name else None
        review.write_text(json.dumps(manifest))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review), (1, 0))
        for entry in manifest["entries"]:
            if Path(entry["current_path"]).name == text.name:
                entry["suggested_file_name"] = "2024-04-09_Notes.pdf"
        review.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(passport_review.PassportReviewError, "Suggested extension"):
            passport_review.apply_review(self.conn, self.config, review)

    def test_content_rename_survives_rescan_and_replan(self) -> None:
        """A targeted rename updates all views and is never queued for copying again."""
        copy = self.folder / "2024-02-03_IMG_1234.txt"
        copy.write_bytes(b"meeting minutes")
        self._record(copy)
        signed = self.folder / "signed.pdf"
        signed.write_bytes(b"signed document")
        self._record(signed, signed=True)
        review = self.base / "semantic.json"
        with patch.object(passport_review, "_recognize") as recognize:
            self.assertEqual(
                passport_review.create_review(
                    self.conn, self.config, "identity/passport", review, content_review=True
                ),
                (1, 0, 0),
            )
        recognize.assert_not_called()
        manifest = json.loads(review.read_text())
        entry = manifest["entries"][0]
        self.assertEqual(entry["date_prefix"], "2024-02-03")
        entry["suggested_file_name"] = "Meeting_minutes.txt"
        review.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(passport_review.PassportReviewError, "date prefix"):
            passport_review.apply_review(self.conn, self.config, review)
        entry["suggested_file_name"] = "2019-05-06_Meeting_minutes.txt"
        entry["document_date"] = "2019-05-06"
        review.write_text(json.dumps(manifest))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review), (1, 0))
        entry["document_date"] = "2019-13-40"
        review.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(passport_review.PassportReviewError, "Invalid document_date"):
            passport_review.apply_review(self.conn, self.config, review)
        del entry["document_date"]
        target_name = "2024-02-03_Meeting_minutes.txt"
        entry["suggested_file_name"] = target_name
        review.write_text(json.dumps(manifest))
        with patch.object(common, "get_repo_root", return_value=self.base), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.cmd_passport_apply(argparse.Namespace(report=str(review), execute=True), self.config, self.conn),
                0,
            )
            report_path = self.base / "reports" / "plan" / "migration_plan.csv"
            self.assertIn(target_name, report_path.read_text())
            record = db.get_by_id(self.conn, entry["record_id"])
            self.assertIsNotNone(record)
            db.upsert_file_record(self.conn, db.FileRecord(
                source_id=record.source_id, source_path=record.source_path,
                file_name=copy.name, ext="txt", size_bytes=record.size_bytes, sha256=record.sha256,
            ))
            plan.build_plan(self.conn, self.config, {}, {})
        with report_path.open(newline="", encoding="utf-8") as handle:
            rows = {row["id"]: row for row in csv.DictReader(handle)}
        self.assertEqual(rows[str(entry["record_id"])]["target_file_name"], target_name)
        self.assertEqual(rows[str(entry["record_id"])]["status"], "applied")
        self.assertIn(target_name, (self.folder / "README.md").read_text())
        self.assertIn(target_name, (self.vault / "00_CATALOG_INDEX.html").read_text())
        self.assertEqual(apply.apply_plan(self.conn, self.config).planned, 0)

    def test_new_files_follow_renamed_folder_instead_of_stale_rule_target(self) -> None:
        """A rule still naming the old folder must not recreate it after a folder rename."""
        legacy = self.folder / "OldScans"
        legacy.mkdir()
        copy = legacy / "2012-05-01_Identity_page.jpg"
        copy.write_bytes(b"identity page")
        self._record(copy)
        review = self.base / "folder.json"
        passport_review.create_review(self.conn, self.config, "identity/passport/OldScans", review, content_review=True)
        manifest = json.loads(review.read_text())
        manifest["folders"][0]["suggested_folder_name"] = "Passport_2012"
        review.write_text(json.dumps(manifest))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, execute=True), (0, 1))

        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="test", source_path=str(self.base / "originals" / "OldScans" / "late_scan.pdf"),
            file_name="late_scan.pdf", ext="pdf", size_bytes=1, sha256="new",
        ))
        rules = {
            "categories": [{
                "id": "passport", "patterns": ["OldScans"],
                "target_rel_path": "identity/passport/OldScans", "media_class": "document",
            }],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        with patch.object(common, "get_repo_root", return_value=self.base):
            plan.build_plan(self.conn, self.config, rules, {})
        late = next(record for record in db.iter_all(self.conn) if record.file_name == "late_scan.pdf")
        self.assertEqual((late.status, late.target_rel_path), ("planned", "identity/passport/Passport_2012"))

        db.record_folder_rename(self.conn, "identity/passport/Passport_2012", "identity/passport/Passport_2_2012")
        self.assertEqual(
            db.resolve_folder_alias(db.load_folder_aliases(self.conn), "identity/passport/OldScans/pages"),
            "identity/passport/Passport_2_2012/pages",
        )

    def test_manual_move_updates_views_and_routes_later_files_from_same_source(self) -> None:
        """A reviewed move leaves quarantine, refreshes reports and teaches later planning."""
        quarantine = self.vault / "99_QUARANTINE" / "batch"
        quarantine.mkdir(parents=True)
        copy = quarantine / "2023-01-05_Lease.pdf"
        copy.write_bytes(b"lease")
        self._record(copy)
        record_id = next(db.iter_all(self.conn)).id
        db.update_fields(self.conn, record_id, classification_source="needs_llm")
        with patch.object(common, "get_repo_root", return_value=self.base):
            plan.refresh_reports(self.conn)
        needs_llm = self.base / "reports" / "plan" / "needs_llm.json"
        self.assertEqual([item["id"] for item in json.loads(needs_llm.read_text())], [record_id])

        review = self.base / "move.json"
        passport_review.create_review(self.conn, self.config, "99_QUARANTINE/batch", review, content_review=True)
        manifest = json.loads(review.read_text())
        manifest["entries"][0]["suggested_folder"] = "_META/hidden"
        review.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(passport_review.PassportReviewError, "reserved"):
            passport_review.apply_review(self.conn, self.config, review)
        manifest["entries"][0]["suggested_folder"] = "03_PROPERTY/Lease"
        review.write_text(json.dumps(manifest))
        created: list[str] = []
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, new_folders=created), (1, 0))
        self.assertEqual(created, ["03_PROPERTY", "03_PROPERTY/Lease"])
        self.assertTrue(copy.exists())

        with patch.object(common, "get_repo_root", return_value=self.base), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.cmd_passport_apply(argparse.Namespace(report=str(review), execute=True), self.config, self.conn),
                0,
            )
        moved = db.get_by_id(self.conn, record_id)
        self.assertEqual((moved.target_rel_path, moved.classification_source), ("03_PROPERTY/Lease", "manual"))
        self.assertTrue((self.vault / "03_PROPERTY" / "Lease" / copy.name).is_file())
        self.assertFalse(quarantine.exists())
        self.assertTrue(quarantine.parent.is_dir())
        self.assertEqual(json.loads(needs_llm.read_text()), [])

        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="test", source_path=str(self.base / "originals" / "late.pdf"),
            file_name="late.pdf", ext="pdf", size_bytes=1, sha256="late",
        ))
        with patch.object(common, "get_repo_root", return_value=self.base):
            plan.build_plan(self.conn, self.config, {"categories": [], "never_send_to_llm": []}, {})
        late = next(record for record in db.iter_all(self.conn) if record.file_name == "late.pdf")
        self.assertEqual(
            (late.status, late.target_rel_path, late.classification_source),
            ("planned", "03_PROPERTY/Lease", "learned"),
        )

    def test_content_review_moves_document_pair_together(self) -> None:
        """A complete pair is moved without renaming and survives replanning."""
        paths = self._document_pair()
        review = self.base / "pair.json"
        self.assertEqual(
            passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True),
            (2, 0, 0),
        )
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))
        created: list[str] = []
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, new_folders=created), (2, 0))
        self.assertEqual(created, ["identity/correspondence"])
        self.assertTrue(all(path.exists() for path in paths))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, execute=True), (2, 0))
        for path in paths:
            self.assertEqual((self.vault / "identity" / "correspondence" / path.name).read_bytes(), path.suffix.encode())
            self.assertEqual((self.base / "originals" / path.name).read_bytes(), path.suffix.encode())
        with patch.object(common, "get_repo_root", return_value=self.base):
            plan.build_plan(self.conn, self.config, {"categories": []}, {})
        self.assertEqual(
            {(record.target_rel_path, record.classification_source) for record in db.iter_all(self.conn)},
            {("identity/correspondence", "manual")},
        )

    def test_content_review_moves_applied_member_with_duplicate_companion(self) -> None:
        """A lone vault copy may move when its DOCX/PDF companion is only a duplicate record."""
        docx, pdf = self._document_pair()
        pdf.unlink()
        pdf_id = next(record.id for record in db.iter_all(self.conn) if record.file_name == pdf.name)
        db.update_fields(self.conn, pdf_id, status="duplicate", target_file_name=None)
        pdf_record = next(record for record in db.iter_all(self.conn) if record.id == pdf_id)

        review = self.base / "duplicate-companion.json"
        self.assertEqual(
            passport_review.create_review(
                self.conn, self.config, "identity/passport", review, content_review=True
            ),
            (1, 0, 0),
        )
        manifest = json.loads(review.read_text())
        self.assertEqual(len(manifest["entries"]), 1)
        manifest["entries"][0]["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))

        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, execute=True), (1, 0))
        moved = self.vault / "identity" / "correspondence" / docx.name
        self.assertTrue(moved.is_file())
        self.assertFalse(pdf.exists())
        self.assertEqual((self.base / "originals" / docx.name).read_bytes(), b".docx")
        self.assertEqual(
            (pdf_record.status, pdf_record.target_file_name),
            ("duplicate", None),
        )

        second = self.base / "duplicate-companion-second.json"
        self.assertEqual(
            passport_review.create_review(
                self.conn, self.config, "identity/correspondence", second, content_review=True
            ),
            (1, 0, 0),
        )
        manifest = json.loads(second.read_text())
        manifest["entries"][0]["suggested_folder"] = "identity/archive"
        second.write_text(json.dumps(manifest))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, second, execute=True), (1, 0))
        self.assertTrue((self.vault / "identity" / "archive" / docx.name).is_file())
        self.assertEqual(
            {record.target_rel_path for record in db.iter_all(self.conn)},
            {"identity/archive"},
        )

    def test_content_review_rejects_split_or_inconsistent_pairs(self) -> None:
        """A pair cannot be omitted, split or renamed inconsistently."""
        paths = self._document_pair()
        review = self.base / "pair.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        original = json.loads(review.read_text())
        for problem, error in (
            ("missing", "Both members"),
            ("split", "same folder"),
            ("renamed", "renamed together"),
            ("different_descriptions", "same description"),
        ):
            with self.subTest(problem=problem):
                manifest = copy.deepcopy(original)
                manifest["entries"][0]["suggested_folder"] = "identity/correspondence"
                if problem == "missing":
                    manifest["entries"].pop()
                elif problem == "renamed":
                    manifest["entries"][0]["suggested_file_name"] = "2024-01-02_New.docx"
                    manifest["entries"][1]["suggested_folder"] = "identity/correspondence"
                elif problem == "different_descriptions":
                    manifest["entries"][0]["suggested_file_name"] = "2024-01-02_One.docx"
                    manifest["entries"][1]["suggested_file_name"] = "2024-01-02_Two.pdf"
                    manifest["entries"][1]["suggested_folder"] = "identity/correspondence"
                review.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(passport_review.PassportReviewError, error):
                    passport_review.apply_review(self.conn, self.config, review, execute=True)
                self.assertTrue(all(path.is_file() for path in paths))
                self.assertTrue(all(record.target_rel_path == "identity/passport" for record in db.iter_all(self.conn)))

    def test_content_review_renames_pair_with_individual_dates(self) -> None:
        """Paired files may have different dates but must share the same description."""
        paths = self._document_pair()
        later = paths[1].with_name("2024-01-03_Application.pdf")
        paths[1].rename(later)
        pdf = next(record for record in db.iter_all(self.conn) if record.file_name == paths[1].name)
        db.update_fields(self.conn, pdf.id, target_file_name=later.name)
        review = self.base / "pair-names.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            entry["suggested_file_name"] = f'{entry["date_prefix"]}_Military_Application{Path(entry["current_path"]).suffix}'
            entry["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))
        self.assertEqual(passport_review.apply_review(self.conn, self.config, review, execute=True), (2, 0))
        target = self.vault / "identity" / "correspondence"
        self.assertEqual((target / "2024-01-02_Military_Application.docx").read_bytes(), b".docx")
        self.assertEqual((target / "2024-01-03_Military_Application.pdf").read_bytes(), b".pdf")
        self.assertEqual((self.base / "originals" / paths[1].name).read_bytes(), b".pdf")

    def test_content_review_excludes_incomplete_or_signed_pairs(self) -> None:
        """Unverified or signed groups cannot enter general content review."""
        paths = self._document_pair()
        standalone = self.folder / "ordinary.txt"
        standalone.write_bytes(b"ordinary")
        self._record(standalone)
        records = {record.file_name: record for record in db.iter_all(self.conn)}
        for problem in ("signed", "missing", "not_applied"):
            with self.subTest(problem=problem):
                if problem == "signed":
                    db.update_fields(self.conn, records[paths[1].name].id, is_signed_immutable=True)
                elif problem == "missing":
                    paths[1].rename(paths[1].with_suffix(".missing"))
                else:
                    db.update_fields(self.conn, records[paths[1].name].id, status="planned")
                review = self.base / f"{problem}.json"
                passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
                self.assertEqual(
                    [Path(entry["current_path"]).name for entry in json.loads(review.read_text())["entries"]],
                    [standalone.name],
                )
                if problem == "signed":
                    db.update_fields(self.conn, records[paths[1].name].id, is_signed_immutable=False)
                elif problem == "missing":
                    paths[1].with_suffix(".missing").rename(paths[1])
                else:
                    db.update_fields(self.conn, records[paths[1].name].id, status="applied")

    def test_document_pair_move_rolls_back_on_failure(self) -> None:
        """A failed second destination restores both copies and their index entries."""
        paths = self._document_pair()
        review = self.base / "pair.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))
        original_move = passport_review.fs_safe.exclusive_move
        failed = False

        def fail_second_destination(source: Path, destination: Path) -> None:
            nonlocal failed
            if not failed and destination.parent.name == "correspondence" and destination.suffix == ".pdf":
                failed = True
                raise OSError("simulated failure")
            original_move(source, destination)

        with patch.object(passport_review.fs_safe, "exclusive_move", side_effect=fail_second_destination):
            with self.assertRaisesRegex(passport_review.PassportReviewError, "rolled back"):
                passport_review.apply_review(self.conn, self.config, review, execute=True)
        self.assertTrue(failed)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertFalse((self.vault / "identity" / "correspondence").exists())
        self.assertTrue(all(record.target_rel_path == "identity/passport" for record in db.iter_all(self.conn)))

    def test_content_review_rejects_eligible_files_added_after_review(self) -> None:
        """Apply refuses a stale manifest when an eligible file appeared in an unchanged folder."""
        paths = self._document_pair()
        review = self.base / "stale.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))
        extra = self.vault / "identity" / "passport" / "2024-02-03_Extra.pdf"
        extra.write_bytes(b"extra")
        (self.base / "originals" / extra.name).write_bytes(b"extra")
        self._record(extra)
        with self.assertRaisesRegex(passport_review.PassportReviewError, "changed since review"):
            passport_review.apply_review(self.conn, self.config, review, execute=True)
        self.assertTrue(all(path.is_file() for path in paths))

    def test_document_pair_rechecks_index_before_moving(self) -> None:
        """A pair that becomes signed or changes under the write lock is never moved."""
        paths = self._document_pair()
        review = self.base / "pair.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "identity/correspondence"
        review.write_text(json.dumps(manifest))
        record = next(record for record in db.iter_all(self.conn) if record.file_name == paths[1].name)
        db.update_fields(self.conn, record.id, is_signed_immutable=True)
        with self.assertRaisesRegex(passport_review.PassportReviewError, "no longer matches"):
            passport_review.apply_review(self.conn, self.config, review, execute=True)
        db.update_fields(self.conn, record.id, is_signed_immutable=False)
        pairs = passport_review._movable_document_pairs(self.conn)
        with patch.object(passport_review, "_movable_document_pairs", side_effect=[pairs, pairs, {}]):
            with self.assertRaisesRegex(passport_review.PassportReviewError, "changed during apply"):
                passport_review.apply_review(self.conn, self.config, review, execute=True)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertTrue(all(record.target_rel_path == "identity/passport" for record in db.iter_all(self.conn)))

    def test_emptied_folder_cleanup_does_not_follow_symlinked_parent(self) -> None:
        """Cleanup leaves a generated README behind a symlinked former parent untouched."""
        outside = self.base / "outside"
        (outside / "nested").mkdir(parents=True)
        readme = outside / "nested" / "README.md"
        readme.write_text("Auto-generated by `./bin/vault docs`.\n", encoding="utf-8")
        (self.vault / "linked").symlink_to(outside, target_is_directory=True)
        passport_review._remove_emptied_folder(self.vault, self.vault / "linked" / "nested")
        self.assertTrue(readme.is_file())

    def test_generated_docs_refuse_symlinked_directories_and_files(self) -> None:
        """Refreshing documentation leaves files outside the vault unchanged."""
        copy = self.folder / "scan.pdf"
        copy.write_bytes(b"scan")
        self._record(copy)
        outside = self.base / "outside"
        outside.mkdir()
        readme = outside / "README.md"
        readme.write_text("outside README")
        self.folder.rename(self.base / "original-folder")
        self.folder.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            catalog.generate_readmes(self.conn, self.config)
        self.assertEqual(readme.read_text(), "outside README")

        outside_catalog = outside / "catalog.html"
        outside_catalog.write_text("outside catalog")
        (self.vault / "00_CATALOG_INDEX.html").symlink_to(outside_catalog)
        with self.assertRaises(OSError):
            catalog.generate_catalog_index(self.conn, self.config)
        self.assertEqual(outside_catalog.read_text(), "outside catalog")

    def test_recovery_only_restores_hash_verified_catalog_paths(self) -> None:
        """A stale plan can be repaired without letting evidence bypass hash checks."""
        copy = self.folder / "New_name.txt"
        copy.write_bytes(b"approved")
        self._record(copy)
        record = next(db.iter_all(self.conn))
        snapshot = catalog.generate_catalog_index(self.conn, self.config)
        rel = copy.relative_to(self.vault).as_posix()
        mapping = self.base / "applied.json"
        mapping.write_text(json.dumps({
            "applied": True,
            "entries": [{"record_id": record.id, "applied_path": rel, "sha256": record.sha256}],
        }))
        mapping.chmod(0o600)
        db.update_fields(self.conn, record.id, status="planned", target_file_name="Old_name.txt")
        copy.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            index_recovery.recover(self.conn, self.config, snapshot, mapping, execute=True)
        self.assertEqual(db.get_by_id(self.conn, record.id).status, "planned")
        copy.write_bytes(b"approved")
        self.assertEqual(index_recovery.recover(self.conn, self.config, snapshot, mapping, execute=False), 1)
        self.assertEqual(db.get_by_id(self.conn, record.id).target_file_name, "Old_name.txt")
        self.assertEqual(index_recovery.recover(self.conn, self.config, snapshot, mapping, execute=True), 1)
        self.assertEqual(db.get_by_id(self.conn, record.id).target_file_name, copy.name)

    def test_apply_uses_exclusive_move_and_rejects_concurrent_destination(self) -> None:
        """A file created concurrently at the destination is preserved and triggers rollback."""
        original = self.folder / "2024-02-03_IMG_1234.txt"
        original.write_bytes(b"original content")
        self._record(original)
        review = self.base / "concurrent.json"
        passport_review.create_review(self.conn, self.config, "identity/passport", review, content_review=True)
        manifest = json.loads(review.read_text())
        target = self.folder / "2024-02-03_Renamed.txt"
        manifest["entries"][0]["suggested_file_name"] = target.name
        review.write_text(json.dumps(manifest))

        real_move = passport_review.fs_safe.exclusive_move

        def race_destination(src: Path, dst: Path) -> None:
            if dst == target:
                dst.write_bytes(b"concurrent file")
            real_move(src, dst)

        with (
            patch.object(passport_review.fs_safe, "exclusive_move", side_effect=race_destination),
            self.assertRaisesRegex(passport_review.PassportReviewError, "Rename destination appeared during apply"),
        ):
            passport_review.apply_review(self.conn, self.config, review, execute=True)
        self.assertEqual(target.read_bytes(), b"concurrent file")
        self.assertEqual(original.read_bytes(), b"original content")

    def test_regular_apply_refuses_to_overwrite_existing_copy(self) -> None:
        """A stale or conflicting plan leaves existing bytes and row status untouched."""
        copy = self.folder / "Existing.txt"
        copy.write_bytes(b"vault copy")
        self._record(copy)
        record = next(db.iter_all(self.conn))
        db.update_fields(self.conn, record.id, status="planned")
        for execute in (False, True):
            stats = apply.apply_plan(self.conn, self.config, execute=execute)
            self.assertEqual(stats.applied, 0)
            self.assertIn("refusing to overwrite", stats.errors[0])
        self.assertEqual(copy.read_bytes(), b"vault copy")
        self.assertEqual(db.get_by_id(self.conn, record.id).status, "planned")

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("swift"), "macOS Vision is required")
    def test_native_ocr_on_blank_fixture(self) -> None:
        """The native helper processes an actual image without returning recognized text."""
        def chunk(kind: bytes, data: bytes) -> bytes:
            """Encode one PNG chunk."""
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        image = self.base / "blank.png"
        header = struct.pack(">IIBBBBB", 200, 200, 8, 2, 0, 0, 0)
        pixels = (b"\x00" + b"\xff" * 600) * 200
        image.write_bytes(
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels))
            + chunk(b"IEND", b"")
        )
        result = passport_review._recognize([image])
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].get("error"))
        self.assertEqual(result[0]["pages"][0]["kind"], "unknown")


if __name__ == "__main__":
    unittest.main()
