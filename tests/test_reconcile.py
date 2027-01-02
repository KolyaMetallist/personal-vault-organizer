"""Tests for missing-copy review and content-based suppression."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.core import apply, cli, common, db, plan, reconcile, scan


class ReconcileTests(unittest.TestCase):
    """Exercise the reconciliation workflow only in an isolated temporary vault."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / "vault"
        self.folder = self.vault / "quarantine"
        self.folder.mkdir(parents=True)
        self.source = self.root / "source"
        self.source.mkdir()
        self.conn = db.connect(self.root / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {
            "vault_root": str(self.vault),
            "sources": [{"source_id": "work", "path": str(self.source), "enabled": True}],
            "dial_api": {"enabled": False},
        }
        self.report = self.root / "review.json"

    def _record(
        self, name: str, content: bytes, *, status: str = "applied", bundle_id: str | None = None
    ) -> db.FileRecord:
        """Insert a record without creating its vault copy."""
        source = self.source / name
        source.write_bytes(content)
        file_id = db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="work", source_path=str(source), file_name=name, ext=source.suffix.lstrip("."),
                size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                target_rel_path="quarantine", target_file_name=name, bundle_id=bundle_id, status=status,
            ),
        )
        return db.get_by_id(self.conn, file_id)

    def _plan(self) -> None:
        """Replan using test-local reports and no network calls."""
        (self.root / "reports").mkdir(exist_ok=True)
        with patch.object(common, "get_repo_root", return_value=self.root):
            plan.build_plan(self.conn, self.config, {"categories": []}, {})

    def test_review_and_apply_suppress_existing_and_future_duplicates(self) -> None:
        missing = self._record("missing.txt", b"same")
        present = self._record("present.txt", b"same")
        (self.folder / "present.txt").write_bytes(b"same")
        pending = self._record("pending.txt", b"same", status="planned")
        self._record("other.txt", b"different", status="planned")

        entries = reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        self.assertEqual([entry["id"] for entry in entries], [missing.id])
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)
        self.assertEqual(db.get_by_id(self.conn, missing.id).status, "applied")
        self.assertEqual(reconcile.apply_review(self.conn, self.config, self.report), (1, 1))
        self.assertEqual(db.get_by_id(self.conn, pending.id).status, "suppressed")
        self.assertEqual(db.get_by_id(self.conn, present.id).status, "applied")
        self.assertTrue((self.folder / "present.txt").is_file())

        new_copy = self.source / "new-copy.txt"
        new_copy.write_bytes(b"same")
        scan.scan_selected_files(self.conn, self.config, "work", [self.source / "missing.txt", new_copy])
        self._plan()
        records = {record.file_name: record for record in db.iter_all(self.conn)}
        self.assertEqual(records["missing.txt"].status, "suppressed")
        self.assertEqual(records["new-copy.txt"].status, "suppressed")
        self.assertEqual(records["present.txt"].status, "applied")
        self.assertEqual(records["other.txt"].status, "planned")
        self.assertFalse(any(item["id"] == missing.id for item in json.loads(
            (self.root / "reports" / "plan" / "needs_llm.json").read_text()
        )))

    def test_changed_review_is_rejected_without_database_changes(self) -> None:
        missing = self._record("missing.txt", b"one")
        other = self._record("other.txt", b"two")
        (self.folder / "other.txt").write_bytes(b"two")
        reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        (self.folder / "missing.txt").write_bytes(b"restored")
        with self.assertRaisesRegex(reconcile.ReconcileError, "changed since review"):
            reconcile.apply_review(self.conn, self.config, self.report)
        self.assertEqual(db.get_by_id(self.conn, missing.id).status, "applied")
        self.assertEqual(db.get_by_id(self.conn, other.id).status, "applied")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM suppressed_content").fetchone()[0], 0)

    def test_malformed_review_entries_are_rejected_without_tombstones(self) -> None:
        """Edited entries with missing keys, wrong types, or unsafe paths raise ReconcileError."""
        missing = self._record("missing.txt", b"document")
        reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        base = json.loads(self.report.read_text(encoding="utf-8"))
        valid = base["entries"][0]
        bad_entries: list[object] = [
            "not-a-dict",
            {key: value for key, value in valid.items() if key != "id"},
            {key: value for key, value in valid.items() if key != "sha256"},
            {key: value for key, value in valid.items() if key != "vault_path"},
            {**valid, "id": str(valid["id"])},
            {**valid, "id": True},
            {**valid, "id": 0},
            {**valid, "sha256": 123},
            {**valid, "sha256": "NOT-A-SHA"},
            {**valid, "sha256": valid["sha256"].upper()},
            {**valid, "vault_path": None},
            {**valid, "vault_path": ""},
            {**valid, "vault_path": "/abs/file.txt"},
            {**valid, "vault_path": "../escape.txt"},
            {**valid, "extra": 1},
        ]
        for bad_entry in bad_entries:
            with self.subTest(entry=bad_entry):
                self.report.write_text(json.dumps({**base, "entries": [bad_entry]}), encoding="utf-8")
                with self.assertRaisesRegex(reconcile.ReconcileError, "Invalid review report"):
                    reconcile.apply_review(self.conn, self.config, self.report)
        self.assertEqual(db.get_by_id(self.conn, missing.id).status, "applied")
        self.assertFalse(db.has_suppressed_content(self.conn))

    def test_unsafe_review_path_is_rejected_before_index_changes(self) -> None:
        """A valid review must still be private and read through a link-free path."""
        missing = self._record("missing.txt", b"document")
        reviewed = self.root / "reviewed"
        reviewed.mkdir()
        report = reviewed / "review.json"
        reconcile.create_review(self.conn, self.config, "quarantine", report)
        self.report.symlink_to(report)
        linked_directory = self.root / "linked-review"
        linked_directory.symlink_to(reviewed, target_is_directory=True)

        for unsafe in (self.report, linked_directory / report.name):
            with self.subTest(path=unsafe):
                with self.assertRaisesRegex(reconcile.ReconcileError, "Invalid review report"):
                    reconcile.apply_review(self.conn, self.config, unsafe)

        report.chmod(0o644)
        with self.assertRaisesRegex(reconcile.ReconcileError, "0600"):
            reconcile.apply_review(self.conn, self.config, report)
        self.assertEqual(db.get_by_id(self.conn, missing.id).status, "applied")
        self.assertFalse(db.has_suppressed_content(self.conn))

    def test_partial_bundle_and_unhashable_copy_are_rejected(self) -> None:
        self._record("signed.pdf", b"document", bundle_id="signed")
        self._record("signed.pdf.p7s", b"signature", bundle_id="signed")
        (self.folder / "signed.pdf.p7s").write_bytes(b"signature")
        with self.assertRaisesRegex(reconcile.ReconcileError, "complete bundle"):
            reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        self.assertFalse(self.report.exists())
        self.conn.execute("UPDATE files SET bundle_id = NULL, sha256 = NULL WHERE file_name = 'signed.pdf'")
        self.conn.commit()
        with self.assertRaisesRegex(reconcile.ReconcileError, "no usable SHA-256"):
            reconcile.create_review(self.conn, self.config, "quarantine", self.report)

    def test_missing_parent_directory_does_not_count_as_deleted_file(self) -> None:
        record = self._record("missing.txt", b"one")
        db.update_fields(self.conn, record.id, target_rel_path="quarantine/unavailable")
        with self.assertRaisesRegex(reconcile.ReconcileError, "Cannot access vault directory"):
            reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        self.assertEqual(db.get_by_id(self.conn, record.id).status, "applied")

    def test_complete_missing_bundle_can_be_reconciled(self) -> None:
        first = self._record("signed.pdf", b"document", bundle_id="signed")
        second = self._record("signed.pdf.p7s", b"signature", bundle_id="signed")
        entries = reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        self.assertEqual({entry["id"] for entry in entries}, {first.id, second.id})
        self.assertEqual(reconcile.apply_review(self.conn, self.config, self.report), (2, 0))
        self._plan()
        self.assertEqual(db.get_by_id(self.conn, first.id).status, "suppressed")
        self.assertEqual(db.get_by_id(self.conn, second.id).status, "suppressed")

    def test_cli_review_execute_and_refresh_reports(self) -> None:
        missing = self._record("missing.txt", b"document")
        parser = cli._build_parser()
        review = parser.parse_args(["reconcile-missing", "--folder", "quarantine", "--report", str(self.report)])
        execute = parser.parse_args(["reconcile-missing", "--report", str(self.report), "--execute"])
        (self.root / "reports").mkdir()
        with patch.object(common, "get_repo_root", return_value=self.root):
            self.assertEqual(cli.cmd_reconcile_missing(review, self.config, self.conn), 0)
            self.assertEqual(cli.cmd_reconcile_missing(execute, self.config, self.conn), 0)
        self.assertEqual(db.get_by_id(self.conn, missing.id).status, "suppressed")
        self.assertIn("suppressed", (self.root / "reports" / "plan" / "migration_plan.csv").read_text())

    def test_tombstone_blocks_whole_pending_bundle_and_apply(self) -> None:
        self._record("missing.txt", b"same")
        first = self._record("pair.docx", b"same", status="planned", bundle_id="pair")
        second = self._record("pair.pdf", b"other", status="planned", bundle_id="pair")
        reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        reconcile.apply_review(self.conn, self.config, self.report)
        self.assertEqual(db.get_by_id(self.conn, first.id).status, "suppressed")
        self.assertEqual(db.get_by_id(self.conn, second.id).status, "suppressed")
        db.update_fields(self.conn, second.id, status="planned")
        result = apply.apply_plan(self.conn, self.config, execute=True)
        self.assertEqual(result.applied, 0)
        self.assertTrue(any("blocked by a deletion" in error for error in result.errors))
        self._plan()
        self.assertEqual(db.get_by_id(self.conn, second.id).status, "suppressed")

    def test_apply_refuses_changed_source_before_copying(self) -> None:
        self._record("missing.txt", b"deleted content")
        planned = self._record("pending.txt", b"original", status="planned")
        reconcile.create_review(self.conn, self.config, "quarantine", self.report)
        reconcile.apply_review(self.conn, self.config, self.report)
        Path(planned.source_path).write_bytes(b"deleted content")
        result = apply.apply_plan(self.conn, self.config, execute=True)
        self.assertEqual(result.applied, 0)
        self.assertTrue(any("source changed since scan" in error for error in result.errors))
        self.assertFalse((self.folder / "pending.txt").exists())


if __name__ == "__main__":
    unittest.main()
