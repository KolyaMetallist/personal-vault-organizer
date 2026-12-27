"""Tests for protected-file moves without filename changes."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts.core import common, db, signed_move


class SignedMoveTests(unittest.TestCase):
    """Exercise protected moves using only temporary source and vault files."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.vault = self.base / "vault"
        self.folder = self.vault / "finance" / "inbox"
        self.folder.mkdir(parents=True)
        self.originals = self.base / "originals"
        self.originals.mkdir()
        self.conn = db.connect(self.base / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {"vault_root": str(self.vault)}
        self.report = self.base / "review.json"

    def _record(self, name: str, data: bytes, *, bundle_id: str | None = None) -> Path:
        """Create an indexed vault copy and an unchanged source original."""
        source = self.originals / name
        source.write_bytes(data)
        copy = self.folder / f"2024-01-01_{name}"
        copy.write_bytes(data)
        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="test", source_path=str(source), file_name=name, ext=copy.suffix,
            size_bytes=len(data), sha256=common.sha256_file(copy), bundle_id=bundle_id,
            is_signed_immutable=bundle_id is not None, target_rel_path="finance/inbox",
            target_file_name=copy.name, status="applied",
        ))
        return copy

    def _review(self, destination: str = "finance/cases/bank") -> dict:
        """Create a review and assign all its entries to one reviewed case."""
        signed_move.create_review(self.conn, self.config, "finance/inbox", self.report)
        manifest = json.loads(self.report.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = destination
            entry["case_id"] = "bank_case"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    def test_move_preserves_names_contents_and_originals(self) -> None:
        """A complete protected bundle moves directly with its index and audit journal."""
        paths = [
            self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="bundle"),
            self._record("document.pdf.p7s", b"signature", bundle_id="bundle"),
        ]
        self._review()
        self.assertEqual(
            signed_move.apply_review(self.conn, self.config, self.report),
            (2, ["finance/cases", "finance/cases/bank"]),
        )
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report, execute=True)[0], 2)
        for path in paths:
            target = self.vault / "finance" / "cases" / "bank" / path.name
            self.assertTrue(target.is_file())
            self.assertFalse(path.exists())
            self.assertEqual(target.read_bytes(), (self.originals / path.name.removeprefix("2024-01-01_")).read_bytes())
        self.assertEqual({record.target_rel_path for record in db.iter_all(self.conn)}, {"finance/cases/bank"})
        self.assertTrue((self.base / "review-applied.json").is_file())
        self.assertFalse((self.base / "review-pending.json").exists())

    def test_renames_pair_in_place_keeping_signature_chain(self) -> None:
        """A signed pair may be renamed together while each signature extension chain is kept."""
        paths = [
            self._record("Б-453 10.11.2026.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="bundle"),
            self._record("Б-453 10.11.2026.pdf.p7s", b"signature", bundle_id="bundle"),
        ]
        signed_move.create_review(self.conn, self.config, "finance/inbox", self.report)
        manifest = json.loads(self.report.read_text())
        for entry in manifest["entries"]:
            chain = ".pdf.p7s" if entry["current_path"].endswith(".p7s") else ".pdf"
            entry["suggested_file_name"] = "2026-11-10_Reply" + chain.replace(".pdf.p7s", ".p7s")
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "extension chain"):
            signed_move.apply_review(self.conn, self.config, self.report)
        for entry in manifest["entries"]:
            entry["suggested_file_name"] = (
                "2026-11-10_Reply_B.pdf.p7s" if entry["current_path"].endswith(".p7s") else "2026-11-10_Reply_A.pdf"
            )
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "share their renamed base name"):
            signed_move.apply_review(self.conn, self.config, self.report)
        for entry in manifest["entries"]:
            entry["suggested_file_name"] = "2026-11-10_Reply.pdf" + (
                ".p7s" if entry["current_path"].endswith(".p7s") else ""
            )
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report, execute=True)[0], 2)
        self.assertFalse(any(path.exists() for path in paths))
        for name in ("2026-11-10_Reply.pdf", "2026-11-10_Reply.pdf.p7s"):
            self.assertTrue((self.folder / name).is_file())
        self.assertEqual(
            {record.target_file_name for record in db.iter_all(self.conn)},
            {"2026-11-10_Reply.pdf", "2026-11-10_Reply.pdf.p7s"},
        )

    def test_review_skips_contents_of_indexed_container_directory(self) -> None:
        """Unpacked files inside a directory indexed as one record do not block the review."""
        signed = self._record("reply.pdf.p7s", b"signature", bundle_id="bundle")
        container = self.folder / "appeal.pdf.asice"
        container.mkdir()
        (container / "appeal.pdf.asice").write_bytes(b"container")
        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="test", source_path=str(self.originals / "appeal.pdf.asice"), file_name=container.name,
            ext=".asice", size_bytes=0, sha256="0" * 64, is_signed_immutable=True,
            target_rel_path="finance/inbox", target_file_name=container.name, status="applied",
        ))
        signed_move.create_review(self.conn, self.config, "finance/inbox", self.report)
        manifest = json.loads(self.report.read_text())
        self.assertEqual(
            [entry["current_path"] for entry in manifest["entries"]], [signed.relative_to(self.vault).as_posix()]
        )

    def test_explicit_companions_move_with_protected_case(self) -> None:
        """A reviewed ordinary companion moves in the same transaction as the signed file."""
        protected = self._record("case.pdf.asice", b"container", bundle_id="signed")
        companion = self._record("case-notes.docx", b"document")
        count = signed_move.create_review(
            self.conn, self.config, "finance/inbox", self.report,
            include=[str(companion.relative_to(self.vault))],
        )
        self.assertEqual(count, 2)
        manifest = json.loads(self.report.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "finance/cases/bank"
            entry["case_id"] = "bank_case"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report, execute=True)[0], 2)
        for path in (protected, companion):
            self.assertTrue((self.vault / "finance" / "cases" / "bank" / path.name).is_file())
            self.assertFalse(path.exists())

    def test_companion_needs_protected_member_in_its_case(self) -> None:
        """An explicitly included ordinary document cannot move alone or under another case."""
        self._record("case.pdf.asice", b"container", bundle_id="signed")
        companion = self._record("case-notes.docx", b"document")
        signed_move.create_review(
            self.conn, self.config, "finance/inbox", self.report,
            include=[str(companion.relative_to(self.vault))],
        )
        manifest = json.loads(self.report.read_text())
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "finance/cases/bank"
            entry["case_id"] = "ordinary" if entry["current_path"].endswith(".docx") else "protected"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "no protected case member"):
            signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        self.assertTrue(companion.is_file())

    def test_included_companion_expands_indexed_pair(self) -> None:
        """Including one ordinary companion automatically includes its indexed partner."""
        self._record("case.pdf.asice", b"container", bundle_id="signed")
        docx = self._record("application.docx", b"document", bundle_id="pair")
        pdf = self._record("application.pdf", b"pdf", bundle_id="pair")
        for record in db.iter_all(self.conn):
            if record.bundle_id == "pair":
                db.update_fields(self.conn, record.id, is_signed_immutable=False)
        count = signed_move.create_review(
            self.conn, self.config, "finance/inbox", self.report,
            include=[str(docx.relative_to(self.vault))],
        )
        self.assertEqual(count, 3)
        manifest = json.loads(self.report.read_text())
        names = {Path(entry["current_path"]).name for entry in manifest["entries"]}
        self.assertTrue({docx.name, pdf.name}.issubset(names))
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "finance/cases/bank"
            entry["case_id"] = "case"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report, execute=True)[0], 3)

    def test_explicit_case_members_cannot_be_omitted_or_left_behind(self) -> None:
        """A manually declared case cannot be split by an incomplete manifest."""
        self._record("case.pdf.asice", b"container", bundle_id="signed")
        companion = self._record("case-notes.docx", b"document")
        signed_move.create_review(
            self.conn, self.config, "finance/inbox", self.report,
            include=[str(companion.relative_to(self.vault))],
        )
        manifest = json.loads(self.report.read_text())
        manifest["required_cases"] = {"case": [entry["record_id"] for entry in manifest["entries"]]}
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "finance/cases/bank"
            entry["case_id"] = "case"
        removed = manifest["entries"].pop()
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "membership|case member is missing"):
            signed_move.apply_review(self.conn, self.config, self.report)
        removed["suggested_folder"] = None
        removed["case_id"] = None
        manifest["entries"].append(removed)
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "Required case must move completely"):
            signed_move.apply_review(self.conn, self.config, self.report)

    def test_unrelated_file_not_explicitly_included_is_rejected(self) -> None:
        """Adding an unrelated unsigned file to a manifest does not authorize its move."""
        self._record("case.pdf.asice", b"container", bundle_id="signed")
        self._record("unrelated.docx", b"document")
        manifest = self._review()
        record = next(record for record in db.iter_all(self.conn) if record.file_name == "unrelated.docx")
        manifest["entries"].append({
            "record_id": record.id,
            "current_path": f"finance/inbox/{record.target_file_name}",
            "source_file_name": record.file_name,
            "sha256": record.sha256,
            "suggested_folder": "finance/cases/bank",
            "case_id": "bank_case",
        })
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "no protected case member"):
            signed_move.apply_review(self.conn, self.config, self.report)

    def test_complete_protected_folder_rename_and_alias(self) -> None:
        """A fully reviewed protected folder is renamed as a unit and recorded as an alias."""
        protected = self._record("case.pdf.asice", b"container", bundle_id="signed")
        companion = self._record("notes.docx", b"notes")
        (self.folder / "README.md").write_text("existing documentation")
        signed_move.create_review(
            self.conn, self.config, "finance/inbox", self.report,
            include=[str(companion.relative_to(self.vault))],
        )
        manifest = json.loads(self.report.read_text())
        manifest["rename_folder_to"] = "finance/renamed"
        manifest["required_cases"] = {"case": [entry["record_id"] for entry in manifest["entries"]]}
        for entry in manifest["entries"]:
            entry["suggested_folder"] = "finance/renamed"
            entry["case_id"] = "case"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report), (2, ["finance/renamed"]))
        self.assertEqual(signed_move.apply_review(self.conn, self.config, self.report, execute=True)[0], 2)
        self.assertFalse(self.folder.exists())
        destination = self.vault / "finance" / "renamed"
        self.assertTrue(all((destination / path.name).is_file() for path in (protected, companion)))
        self.assertEqual((destination / "README.md").read_text(), "existing documentation")
        self.assertEqual(db.load_folder_aliases(self.conn)["finance/inbox"], "finance/renamed")
        self.assertEqual({record.target_rel_path for record in db.iter_all(self.conn)}, {"finance/renamed"})

    def test_protected_folder_rename_rejects_unreviewed_content_and_rolls_back(self) -> None:
        """An unreviewed file or database failure cannot partially rename the folder."""
        source = self._record("case.pdf.asice", b"container", bundle_id="signed")
        manifest = self._review("finance/renamed")
        manifest["rename_folder_to"] = "finance/renamed"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        extra = self.folder / "unreviewed.txt"
        extra.write_text("unreviewed")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "files not included"):
            signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        extra.unlink()
        with patch.object(db, "record_folder_rename", side_effect=sqlite3.OperationalError("simulated failure")):
            with self.assertRaisesRegex(signed_move.SignedMoveError, "changes rolled back"):
                signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        self.assertTrue(source.is_file())
        self.assertFalse((self.vault / "finance" / "renamed").exists())
        self.assertEqual(next(db.iter_all(self.conn)).target_rel_path, "finance/inbox")

    def test_recovers_interrupted_protected_folder_rename(self) -> None:
        """Recovery restores a renamed directory as a unit when the index was not committed."""
        source = self._record("case.pdf.asice", b"container", bundle_id="signed")
        manifest = self._review("finance/renamed")
        entry = manifest["entries"][0]
        destination = self.vault / "finance" / "renamed"
        pending = self.base / "review-pending.json"
        signed_move._write_private(pending, {
            "version": 1,
            "folder_rename": {"current_path": "finance/inbox", "applied_path": "finance/renamed"},
            "moves": [{
                "record_id": entry["record_id"], "current_path": entry["current_path"],
                "applied_path": f"finance/renamed/{source.name}", "sha256": entry["sha256"],
            }],
        })
        signed_move._exclusive_move(self.folder, destination)
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending, execute=True), ("before", 1))
        self.assertTrue(source.is_file())
        self.assertFalse(destination.exists())

    def test_finalizes_committed_protected_folder_rename(self) -> None:
        """An uncertain commit leaves a complete folder and alias for journal recovery."""
        source = self._record("case.pdf.asice", b"container", bundle_id="signed")
        manifest = self._review("finance/renamed")
        manifest["rename_folder_to"] = "finance/renamed"
        self.report.write_text(json.dumps(manifest), encoding="utf-8")

        class CommittedThenFailed(sqlite3.Connection):
            """Simulate a successful commit reported as an error."""

            def commit(self) -> None:
                super().commit()
                raise sqlite3.OperationalError("uncertain commit")

        connection = sqlite3.connect(self.base / "index.db", factory=CommittedThenFailed)
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        with self.assertRaisesRegex(signed_move.SignedMoveError, "commit outcome is uncertain"):
            signed_move.apply_review(connection, self.config, self.report, execute=True)
        pending = self.base / "review-pending.json"
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending, execute=True), ("after", 1))
        self.assertTrue((self.vault / "finance" / "renamed" / source.name).is_file())
        self.assertEqual(db.load_folder_aliases(self.conn)["finance/inbox"], "finance/renamed")

    def test_refresh_protection_flags_preserves_files_and_covers_partners(self) -> None:
        """Detected PDF signatures and archive ADOC files strengthen paired index flags."""
        pdf = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="pair")
        docx = self._record("document.docx", b"document", bundle_id="pair")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as data:
            data.writestr("META-INF/signatures.xml", "signature")
        adoc = self._record("signed.adoc", archive.getvalue())
        for record in db.iter_all(self.conn):
            db.update_fields(self.conn, record.id, is_signed_immutable=False)
        signed_move.create_review(self.conn, self.config, "finance/inbox", self.report)
        self.assertEqual(signed_move.refresh_protection_flags(self.conn, self.config, self.report), 3)
        self.assertFalse(any(record.is_signed_immutable for record in db.iter_all(self.conn)))
        self.assertEqual(signed_move.refresh_protection_flags(self.conn, self.config, self.report, execute=True), 3)
        self.assertTrue(all(record.is_signed_immutable for record in db.iter_all(self.conn)))
        self.assertTrue(all(path.is_file() for path in (pdf, docx, adoc)))
        self.assertEqual(signed_move.refresh_protection_flags(self.conn, self.config, self.report), 0)

    def test_refresh_flags_rejects_missing_partner_and_changed_content(self) -> None:
        """Incomplete bundles or changed copies block the entire protection update."""
        pdf = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        self._record("document.docx", b"document")
        signed_move.create_review(self.conn, self.config, "finance/inbox", self.report)
        manifest = json.loads(self.report.read_text())
        manifest["entries"] = [entry for entry in manifest["entries"] if entry["current_path"].endswith(".pdf")]
        self.report.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "bundle member is not reviewed"):
            signed_move.refresh_protection_flags(self.conn, self.config, self.report, execute=True)
        pdf.write_bytes(b"changed")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "changed since review"):
            signed_move.refresh_protection_flags(self.conn, self.config, self.report, execute=True)
        self.assertFalse(any(record.is_signed_immutable for record in db.iter_all(self.conn)))

    def test_rejects_split_bundle_and_case_insensitive_collision(self) -> None:
        """A protected bundle cannot be split or overwrite an existing case variant."""
        first = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="bundle")
        self._record("document.pdf.p7s", b"signature", bundle_id="bundle")
        manifest = self._review()
        manifest["entries"][1]["suggested_folder"] = None
        manifest["entries"][1]["case_id"] = None
        self.report.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(signed_move.SignedMoveError, "Bundle must move completely"):
            signed_move.apply_review(self.conn, self.config, self.report)
        manifest["entries"][1]["suggested_folder"] = "finance/cases/bank"
        manifest["entries"][1]["case_id"] = "bank_case"
        self.report.write_text(json.dumps(manifest))
        destination = self.vault / "finance" / "cases" / "bank"
        destination.mkdir(parents=True)
        (destination / first.name.upper()).write_bytes(b"existing")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "collision"):
            signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        self.assertTrue(first.exists())

    def test_rollback_restores_files_and_index_on_move_failure(self) -> None:
        """A failed later move restores prior members and retains a recovery journal."""
        paths = [
            self._record("one.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="bundle"),
            self._record("two.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]", bundle_id="bundle"),
        ]
        self._review()
        move = signed_move._exclusive_move
        failed = False

        def fail_second(source: Path, destination: Path) -> None:
            nonlocal failed
            if not failed and source.name.endswith("two.pdf"):
                failed = True
                raise OSError("simulated failure")
            move(source, destination)

        with patch.object(signed_move, "_exclusive_move", side_effect=fail_second):
            with self.assertRaisesRegex(signed_move.SignedMoveError, "changes rolled back"):
                signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        self.assertTrue(failed)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertEqual({record.target_rel_path for record in db.iter_all(self.conn)}, {"finance/inbox"})
        self.assertFalse((self.vault / "finance" / "cases").exists())
        self.assertTrue((self.base / "review-pending.json").is_file())

    def test_rejects_changed_file_and_incomplete_detected_pair(self) -> None:
        """Changed contents or an omitted signature partner block the entire move."""
        pdf = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        signature = self._record("document.pdf.p7s", b"signature")
        manifest = self._review()
        manifest["entries"] = [entry for entry in manifest["entries"] if not entry["current_path"].endswith(".p7s")]
        self.report.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(signed_move.SignedMoveError, "Detected bundle"):
            signed_move.apply_review(self.conn, self.config, self.report)
        pdf.write_bytes(b"changed")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "changed since review"):
            signed_move.apply_review(self.conn, self.config, self.report, execute=True)
        self.assertTrue(signature.exists())

    def test_recovers_interrupted_move_and_finalizes_committed_journal(self) -> None:
        """A journal supports rollback before commit and finalization after commit."""
        source = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        manifest = self._review()
        entry = manifest["entries"][0]
        destination = self.vault / "finance" / "cases" / "bank" / source.name
        destination.parent.mkdir(parents=True)
        pending = self.base / "review-pending.json"
        signed_move._write_private(pending, {
            "version": 1,
            "moves": [{
                "record_id": entry["record_id"], "current_path": entry["current_path"],
                "applied_path": str(destination.relative_to(self.vault)), "sha256": entry["sha256"],
            }],
        })
        signed_move._exclusive_move(source, destination)
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending), ("before", 1))
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending, execute=True), ("before", 1))
        self.assertTrue(source.is_file())
        self.assertTrue((self.base / "review-recovered.json").is_file())

        signed_move._write_private(pending, {
            "version": 1,
            "moves": [{
                "record_id": entry["record_id"], "current_path": entry["current_path"],
                "applied_path": str(destination.relative_to(self.vault)), "sha256": entry["sha256"],
            }],
        })
        signed_move._exclusive_move(source, destination)
        db.update_fields(self.conn, entry["record_id"], target_rel_path="finance/cases/bank")
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending), ("after", 1))
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending, execute=True), ("after", 1))
        self.assertTrue(destination.is_file())
        self.assertTrue((self.base / "review-applied.json").is_file())

    def test_recovery_refuses_ambiguous_copies(self) -> None:
        """Recovery never overwrites a second copy occupying a journaled path."""
        source = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        manifest = self._review()
        entry = manifest["entries"][0]
        destination = self.vault / "finance" / "cases" / "bank" / source.name
        destination.parent.mkdir(parents=True)
        destination.write_bytes(source.read_bytes())
        pending = self.base / "review-pending.json"
        signed_move._write_private(pending, {
            "version": 1,
            "moves": [{
                "record_id": entry["record_id"], "current_path": entry["current_path"],
                "applied_path": str(destination.relative_to(self.vault)), "sha256": entry["sha256"],
            }],
        })
        with self.assertRaisesRegex(signed_move.SignedMoveError, "exactly one copy"):
            signed_move.recover_pending(self.conn, self.config, pending, execute=True)
        self.assertTrue(source.exists())
        self.assertTrue(destination.exists())

    def test_uncertain_commit_leaves_files_for_recovery(self) -> None:
        """A commit error never causes rollback of files after a possible database commit."""
        source = self._record("document.pdf", b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        self._review()
        class CommittedThenFailed(sqlite3.Connection):
            """Simulate a commit whose result is reported as an error."""

            def commit(self) -> None:
                super().commit()
                raise sqlite3.OperationalError("uncertain commit")

        connection = sqlite3.connect(self.base / "index.db", factory=CommittedThenFailed)
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        with self.assertRaisesRegex(signed_move.SignedMoveError, "commit outcome is uncertain"):
            signed_move.apply_review(connection, self.config, self.report, execute=True)
        destination = self.vault / "finance" / "cases" / "bank" / source.name
        self.assertFalse(source.exists())
        self.assertTrue(destination.is_file())
        pending = self.base / "review-pending.json"
        self.assertEqual(signed_move.recover_pending(self.conn, self.config, pending, execute=True), ("after", 1))

    def _folder_record(self, name: str = "scan_set") -> tuple[int, Path]:
        """Create an indexed directory record with two nested files."""
        folder = self.folder / name
        (folder / "series").mkdir(parents=True)
        (folder / "a.dcm").write_bytes(b"one")
        (folder / "series" / "b.dcm").write_bytes(b"three")
        record_id = db.upsert_file_record(self.conn, db.FileRecord(
            source_id="test", source_path=str(self.originals / name), file_name=name, ext="",
            size_bytes=8, target_rel_path="finance/inbox", target_file_name=name, status="applied",
        ))
        return record_id, folder

    def test_folder_move_relocates_directory_and_index(self) -> None:
        """A directory record moves whole; dry-run changes nothing."""
        record_id, folder = self._folder_record()
        with patch.object(common, "report_path", return_value=self.base / "folder-applied.json"):
            dry = signed_move.move_folder_record(self.conn, self.config, record_id, "medical/knee")
            self.assertEqual(dry, ("finance/inbox/scan_set", "medical/knee/scan_set", ["medical", "medical/knee"]))
            self.assertTrue(folder.is_dir())
            signed_move.move_folder_record(self.conn, self.config, record_id, "medical/knee", execute=True)
        target = self.vault / "medical" / "knee" / "scan_set"
        self.assertEqual((target / "series" / "b.dcm").read_bytes(), b"three")
        self.assertFalse(folder.exists())
        record = db.get_by_id(self.conn, record_id)
        self.assertEqual((record.target_rel_path, record.target_file_name), ("medical/knee", "scan_set"))

    def test_folder_move_refuses_changed_size_or_collision(self) -> None:
        """Changed contents or an existing destination block the move."""
        record_id, folder = self._folder_record()
        (self.vault / "medical" / "SCAN_SET").mkdir(parents=True)
        with self.assertRaisesRegex(signed_move.SignedMoveError, "collision"):
            signed_move.move_folder_record(self.conn, self.config, record_id, "medical")
        (folder / "extra").write_bytes(b"x")
        with self.assertRaisesRegex(signed_move.SignedMoveError, "size"):
            signed_move.move_folder_record(self.conn, self.config, record_id, "other")


if __name__ == "__main__":
    unittest.main()
