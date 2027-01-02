"""Tests for duplicate review and removal inside an isolated temporary vault."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.core import db, vault_duplicates


class VaultDuplicatesTests(unittest.TestCase):
    """Exercise duplicate review and deletion without touching a real vault."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.conn = db.connect(self.root / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {"vault_root": str(self.vault)}
        self.report = self.root / "duplicates.json"

    def _place(self, rel: str, content: bytes, *, indexed: bool = True, signed: bool = False) -> None:
        """Write a vault file and optionally index it as applied."""
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if indexed:
            db.upsert_file_record(
                self.conn,
                db.FileRecord(
                    source_id="work", source_path=f"/src/{rel}", file_name=path.name, ext=path.suffix.lstrip("."),
                    size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                    target_rel_path=str(Path(rel).parent), target_file_name=path.name,
                    is_signed_immutable=signed, status="applied",
                ),
            )

    def test_exact_duplicate_is_deleted_and_tombstoned(self) -> None:
        self._place("A/2024-01-01_Doc.pdf", b"same")
        self._place("99_QUARANTINE/scan.pdf", b"same")
        self._place("B/unique.pdf", b"other")
        payload = vault_duplicates.create_review(self.conn, self.config, self.report)
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            [(g["keep"], g["remove"]) for g in payload["exact_groups"]],
            [(["A/2024-01-01_Doc.pdf"], ["99_QUARANTINE/scan.pdf"])],
        )
        self.assertEqual(vault_duplicates.apply_review(self.conn, self.config, self.report), 1)
        self.assertFalse((self.vault / "99_QUARANTINE/scan.pdf").exists())
        self.assertTrue((self.vault / "A/2024-01-01_Doc.pdf").exists())
        statuses = {r.target_file_name: r.status for r in db.iter_all(self.conn)}
        self.assertEqual(statuses["scan.pdf"], "suppressed")
        self.assertEqual(statuses["2024-01-01_Doc.pdf"], "applied")

    def test_malformed_reviewed_groups_are_rejected_without_deleting(self) -> None:
        """Wrongly typed group fields produce `DuplicateError`, not a traceback."""
        self._place("A/doc.pdf", b"same")
        self._place("B/doc.pdf", b"same")
        payload = vault_duplicates.create_review(self.conn, self.config, self.report)
        sha256 = payload["exact_groups"][0]["sha256"]
        member = {"path": "A/doc.pdf", "sha256": sha256}
        bad_sections = {
            "keep is a number": {"exact_groups": [{"sha256": sha256, "keep": 1, "remove": []}]},
            "remove is a string": {"exact_groups": [{"sha256": sha256, "keep": ["A/doc.pdf"], "remove": "B/doc.pdf"}]},
            "path is not a string": {"exact_groups": [{"sha256": sha256, "keep": [1], "remove": ["B/doc.pdf"]}]},
            "group is not an object": {"exact_groups": ["A/doc.pdf"]},
            "cluster member path": {
                "exact_groups": [],
                "similar_images": [{"members": [{"path": 5, "sha256": sha256}], "keep": ["A"], "remove": ["B"]}],
            },
            "cluster keep": {
                "exact_groups": [],
                "similar_images": [{"members": [member], "keep": "A/doc.pdf", "remove": ["B/doc.pdf"]}],
            },
        }
        for label, section in bad_sections.items():
            with self.subTest(label), self.assertRaises(vault_duplicates.DuplicateError):
                self.report.write_text(json.dumps({**payload, "similar_images": [], **section}), encoding="utf-8")
                vault_duplicates.apply_review(self.conn, self.config, self.report)
        self.assertTrue((self.vault / "A/doc.pdf").exists())
        self.assertTrue((self.vault / "B/doc.pdf").exists())

    def test_root_level_signed_copy_cannot_be_removed(self) -> None:
        """A signed record stored with `target_rel_path="."` stays protected at the vault root."""
        self._place("signed.pdf", b"same", signed=True)
        self._place("B/copy.pdf", b"same")
        payload = vault_duplicates.create_review(self.conn, self.config, self.report)
        payload["exact_groups"][0]["keep"] = ["B/copy.pdf"]
        payload["exact_groups"][0]["remove"] = ["signed.pdf"]
        self.report.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(vault_duplicates.DuplicateError, "Protected signed"):
            vault_duplicates.apply_review(self.conn, self.config, self.report)
        self.assertTrue((self.vault / "signed.pdf").exists())

    def test_failed_index_commit_restores_all_files(self) -> None:
        """Files staged for deletion are restored when the index transaction fails."""
        self._place("A/2024-01-01_Doc.pdf", b"same")
        self._place("99_QUARANTINE/scan.pdf", b"same")
        self._place("B/copy.pdf", b"same")
        vault_duplicates.create_review(self.conn, self.config, self.report)
        with (
            patch.object(vault_duplicates.db, "suppress_deleted_content", side_effect=sqlite3.OperationalError("x")),
            self.assertRaisesRegex(vault_duplicates.DuplicateError, "left unchanged"),
        ):
            vault_duplicates.apply_review(self.conn, self.config, self.report)
        remaining = sorted(str(p.relative_to(self.vault)) for p in self.vault.rglob("*") if p.is_file())
        self.assertEqual(remaining, ["99_QUARANTINE/scan.pdf", "A/2024-01-01_Doc.pdf", "B/copy.pdf"])
        self.assertEqual({r.status for r in db.iter_all(self.conn)}, {"applied"})

    def test_incomplete_restore_reports_hidden_recovery_path(self) -> None:
        """A concurrent file blocking rollback surfaces the hidden path instead of claiming no change."""
        self._place("A/2024-01-01_Doc.pdf", b"same")
        self._place("99_QUARANTINE/scan.pdf", b"same")
        self._place("B/copy.pdf", b"same")
        blocked = self.vault / "99_QUARANTINE/scan.pdf"
        vault_duplicates.create_review(self.conn, self.config, self.report)

        def fail_with_concurrent_file(_conn: object) -> int:
            blocked.write_bytes(b"concurrent file")
            raise sqlite3.OperationalError("disk I/O")

        with (
            patch.object(vault_duplicates.db, "suppress_deleted_content", side_effect=fail_with_concurrent_file),
            self.assertRaises(vault_duplicates.DuplicateError) as ctx,
        ):
            vault_duplicates.apply_review(self.conn, self.config, self.report)

        message = str(ctx.exception)
        self.assertIn("rollback was incomplete", message)
        self.assertNotIn("left unchanged", message)
        hidden = [p for p in blocked.parent.iterdir() if p.name.startswith(".scan.pdf.pending-delete-")]
        self.assertEqual(len(hidden), 1)
        self.assertIn(str(blocked), message)
        self.assertIn(str(hidden[0]), message)
        self.assertEqual(hidden[0].read_bytes(), b"same")
        self.assertEqual(blocked.read_bytes(), b"concurrent file")
        self.assertEqual((self.vault / "B/copy.pdf").read_bytes(), b"same")

    def test_signed_copy_is_kept_and_directory_units_are_skipped(self) -> None:
        self._place("A/plain.pdf", b"same")
        self._place("Z/signed.pdf", b"same", signed=True)
        self._place("M/DICOM/x.gif", b"gif", indexed=False)
        self._place("M/DICOM/y.gif", b"gif", indexed=False)
        db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="work", source_path="/src/DICOM", file_name="DICOM", ext=None, size_bytes=0,
                target_rel_path="M", target_file_name="DICOM", status="applied",
            ),
        )
        groups = vault_duplicates.create_review(self.conn, self.config, self.report)["exact_groups"]
        self.assertEqual([(g["keep"], g["remove"]) for g in groups], [(["Z/signed.pdf"], ["A/plain.pdf"])])

        data = json.loads(self.report.read_text())
        data["exact_groups"][0]["keep"], data["exact_groups"][0]["remove"] = ["A/plain.pdf"], ["Z/signed.pdf"]
        self.report.write_text(json.dumps(data))
        with self.assertRaisesRegex(vault_duplicates.DuplicateError, "Protected"):
            vault_duplicates.apply_review(self.conn, self.config, self.report)
        self.assertTrue((self.vault / "Z/signed.pdf").exists())

    def test_changed_content_blocks_deletion(self) -> None:
        self._place("A/one.pdf", b"same")
        self._place("B/two.pdf", b"same")
        vault_duplicates.create_review(self.conn, self.config, self.report)
        (self.vault / "A/one.pdf").write_bytes(b"edited")
        with self.assertRaisesRegex(vault_duplicates.DuplicateError, "changed since review"):
            vault_duplicates.apply_review(self.conn, self.config, self.report)
        self.assertTrue((self.vault / "B/two.pdf").exists())

    def test_resized_image_is_deleted_only_after_review(self) -> None:
        try:
            import imagehash  # noqa: F401
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow and ImageHash are not installed")
        image = Image.new("RGB", (400, 300), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((40, 40, 200, 160), fill="black")
        draw.ellipse((220, 120, 380, 280), fill="gray")
        (self.vault / "P").mkdir()
        image.save(self.vault / "P/large.png")
        image.resize((200, 150)).save(self.vault / "P/small.jpg", quality=80)
        payload = vault_duplicates.create_review(self.conn, self.config, self.report, perceptual=True)
        self.assertEqual(payload["exact_groups"], [])
        [cluster] = payload["similar_images"]
        self.assertEqual((cluster["keep"], cluster["remove"]), (["P/large.png"], []))
        self.assertEqual(vault_duplicates.apply_review(self.conn, self.config, self.report), 0)

        cluster["remove"] = ["P/small.jpg"]
        self.report.write_text(json.dumps(payload))
        self.assertEqual(vault_duplicates.apply_review(self.conn, self.config, self.report), 1)
        self.assertEqual(sorted(p.name for p in (self.vault / "P").iterdir()), ["large.png"])

if __name__ == "__main__":
    unittest.main()
