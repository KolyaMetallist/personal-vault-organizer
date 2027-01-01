"""Tests for layered document recognition and CLI `content-review --recognize`."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.core import cli, common, db, recognize
from scripts.core.infra import fs_safe


class RecognizeTests(unittest.TestCase):
    """Unit tests covering local extraction, DIAL deduplication, and safety gates."""

    def test_parse_json_reply_handles_markdown_fence(self) -> None:
        """Markdown-fenced JSON objects parse cleanly."""
        reply = '```json\n{"doc_type": "passport", "confidence": 0.92}\n```'
        parsed = recognize._parse_json_reply(reply)
        self.assertEqual(parsed["doc_type"], "passport")
        self.assertAlmostEqual(parsed["confidence"], 0.92)

    def test_hash_distance_counts_differing_bits(self) -> None:
        """Hamming distance matches bit differences across hex perceptual hashes."""
        self.assertEqual(recognize._hash_distance("0000", "0000"), 0)
        self.assertEqual(recognize._hash_distance("0000", "000f"), 4)
        self.assertEqual(recognize._hash_distance("ff00", "0000"), 8)

    def test_ocr_score_prefers_more_text_and_higher_confidence(self) -> None:
        """Score rewards both readable character count and confidence."""
        low = recognize._ocr_score("abc", 30.0)
        high = recognize._ocr_score("abc def ghi jkl", 95.0)
        self.assertGreater(high, low)

    def test_recognize_files_reuses_dial_for_identical_dhash_and_blocks_restricted(self) -> None:
        """Identical eligible images share one DIAL call; restricted files never call DIAL."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "folder" / "a.jpg"
            b = root / "folder" / "b_large.jpg"
            secret = root / "folder" / "codes.txt"
            a.parent.mkdir(parents=True)
            a.write_bytes(b"a")
            b.write_bytes(b"b")
            secret.write_text("do-not-send", encoding="utf-8")

            def fake_extract(path: Path, _config: dict) -> tuple[dict, list]:
                if path == secret:
                    return {
                        "method": "text_layer",
                        "text_chars": 100,
                        "ocr_confidence": 100.0,
                        "text_excerpt": "do-not-send",
                        "pages_rendered": 0,
                        "good": False,
                    }, []
                return {
                    "method": "tesseract",
                    "text_chars": 20,
                    "ocr_confidence": 90.0,
                    "text_excerpt": "",
                    "pages_rendered": 1,
                    "perceptual_hash": "0000000000000000" if path == a else "0000000000000001",
                    "good": False,
                }, [object()]

            dial_calls: list[str] = []

            def fake_dial(_config: dict, rel: str, _local: dict, _images: list, _folders: list) -> dict:
                dial_calls.append(rel)
                return {"doc_type": "photo", "confidence": 0.9, "summary": "test"}

            with (
                mock.patch.object(recognize, "extract_local", side_effect=fake_extract),
                mock.patch.object(recognize, "ask_dial", side_effect=fake_dial),
            ):
                results = recognize.recognize_files(
                    root,
                    [(a, True), (b, True), (secret, False)],
                    {"dial_api": {"enabled": True}},
                    use_dial=True,
                )

            self.assertEqual(dial_calls, ["folder/a.jpg"])
            self.assertEqual(results[0]["dial"]["doc_type"], "photo")
            self.assertFalse(results[0]["needs_agent_review"])
            self.assertEqual(results[1]["dial_reused_from"], "folder/a.jpg")
            self.assertFalse(results[1]["needs_agent_review"])
            self.assertEqual(results[2]["dial_skipped"], "never_send_to_llm")
            self.assertTrue(results[2]["needs_agent_review"])

    def test_recognize_files_does_not_reuse_dial_for_text_scans(self) -> None:
        """Scanned document photos with plenty of text get separate DIAL calls."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s1 = root / "folder" / "receipt1.jpg"
            s2 = root / "folder" / "receipt2.jpg"
            s1.parent.mkdir(parents=True)
            s1.write_bytes(b"s1")
            s2.write_bytes(b"s2")

            def fake_extract(_path: Path, _config: dict) -> tuple[dict, list]:
                return {
                    "method": "apple_vision",
                    "text_chars": 250,
                    "ocr_confidence": 75.0,
                    "text_excerpt": "handwritten receipt",
                    "pages_rendered": 1,
                    "mime_type": "image/jpeg",
                    "perceptual_hash": "0000000000000000",
                    "good": True,
                }, [object()]

            dial_calls: list[str] = []

            def fake_dial(_config: dict, rel: str, _local: dict, _images: list, _folders: list) -> dict:
                dial_calls.append(rel)
                return {"doc_type": "receipt", "confidence": 0.9}

            with (
                mock.patch.object(recognize, "extract_local", side_effect=fake_extract),
                mock.patch.object(recognize, "ask_dial", side_effect=fake_dial),
            ):
                results = recognize.recognize_files(
                    root,
                    [(s1, True), (s2, True)],
                    {"dial_api": {"enabled": True}},
                    use_dial=True,
                )

            self.assertEqual(dial_calls, ["folder/receipt1.jpg", "folder/receipt2.jpg"])
            self.assertNotIn("dial_reused_from", results[1])

    def test_recognize_files_does_not_reuse_dial_for_pdf_templates(self) -> None:
        """PDFs with identical visual layout still get separate DIAL calls."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = root / "folder" / "notice1.pdf"
            p2 = root / "folder" / "notice2.pdf"
            p1.parent.mkdir(parents=True)
            p1.write_bytes(b"pdf1")
            p2.write_bytes(b"pdf2")

            def fake_extract(_path: Path, _config: dict) -> tuple[dict, list]:
                return {
                    "method": "text_layer",
                    "text_chars": 500,
                    "ocr_confidence": 100.0,
                    "text_excerpt": "notice",
                    "pages_rendered": 1,
                    "mime_type": "application/pdf",
                    "perceptual_hash": "6347575d00000000",
                    "good": True,
                }, [object()]

            dial_calls: list[str] = []

            def fake_dial(_config: dict, rel: str, _local: dict, _images: list, _folders: list) -> dict:
                dial_calls.append(rel)
                return {"doc_type": "tax_notice", "confidence": 0.95}

            with (
                mock.patch.object(recognize, "extract_local", side_effect=fake_extract),
                mock.patch.object(recognize, "ask_dial", side_effect=fake_dial),
            ):
                results = recognize.recognize_files(
                    root,
                    [(p1, True), (p2, True)],
                    {"dial_api": {"enabled": True}},
                    use_dial=True,
                )

            self.assertEqual(dial_calls, ["folder/notice1.pdf", "folder/notice2.pdf"])
            self.assertNotIn("dial_reused_from", results[1])

    def test_cli_content_review_recognize_blocks_never_send_to_llm_patterns(self) -> None:
        """`content-review --recognize` enforces both DB flag and rules.yaml patterns."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            vault_root = base / "vault"
            src_root = base / "src"
            folder = vault_root / "docs"
            folder.mkdir(parents=True)
            src_root.mkdir()
            normal_file = folder / "2026-01-01_note.txt"
            secret_file = folder / "2026-01-01_recovery.txt"
            normal_file.write_text("hello world", encoding="utf-8")
            secret_file.write_text("secret-code", encoding="utf-8")
            (src_root / "note.txt").write_text("hello world", encoding="utf-8")
            (src_root / "recovery.txt").write_text("secret-code", encoding="utf-8")

            conn = db.connect(base / "vault.db")
            self.addCleanup(conn.close)
            for name, flag in (("note.txt", "normal"), ("recovery.txt", "normal")):
                vpath = folder / f"2026-01-01_{name}"
                spath = src_root / name
                db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="work_mac",
                        source_path=str(spath),
                        file_name=name,
                        ext="txt",
                        size_bytes=vpath.stat().st_size,
                        sha256=common.sha256_file(vpath),
                        md5=common.md5_file(vpath),
                        bundle_id=None,
                        is_signed_immutable=False,
                        security_flag=flag,
                        target_rel_path="docs",
                        target_file_name=vpath.name,
                        status="applied",
                    ),
                )

            config = {
                "vault_root": str(vault_root),
                "dial_api": {"enabled": True, "base_url": "https://example.invalid", "model": "test"},
            }
            report = base / "review.json"
            captured: list[tuple[Path, bool]] = []

            def fake_recognize(_root: Path, items: list[tuple[Path, bool]], _cfg: dict, *, use_dial: bool) -> list:
                self.assertTrue(use_dial)
                captured.extend(items)
                return [
                    {
                        "path": item[0].relative_to(vault_root).as_posix(),
                        "local": {"good": True},
                        "dial": None,
                        "dial_skipped": None if item[1] else "never_send_to_llm",
                        "needs_agent_review": not item[1],
                    }
                    for item in items
                ]

            args = cli._build_parser().parse_args(
                ["content-review", "--folder", "docs", "--report", str(report), "--recognize", "--dial"]
            )
            with (
                mock.patch.object(common, "load_rules", return_value={"never_send_to_llm": ["recovery"]}),
                mock.patch.object(recognize, "recognize_files", side_effect=fake_recognize),
            ):
                rc = cli.cmd_passport_review(args, config, conn)

            self.assertEqual(rc, 0)
            allowed = {path.name: ok for path, ok in captured}
            self.assertEqual(allowed, {"2026-01-01_note.txt": True, "2026-01-01_recovery.txt": False})
            rec_path = base / "review-recognition.json"
            self.assertTrue(rec_path.exists())
            self.assertEqual(rec_path.stat().st_mode & 0o777, 0o600)
            data = json.loads(rec_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["items"]), 2)

    def test_review_rejects_unverified_files_before_extraction(self) -> None:
        """Only in-scope files matching the index and reviewed contents reach extraction."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "vault"
            folder = root / "docs"
            folder.mkdir(parents=True)
            file = folder / "note.txt"
            file.write_text("synthetic note")
            link = folder / "alias.txt"
            link.symlink_to(file)
            digest = common.sha256_file(file)
            conn = db.connect(base / "index.db")
            self.addCleanup(conn.close)
            records = {}
            for name in (file.name, link.name):
                records[name] = db.upsert_file_record(conn, db.FileRecord(
                    source_id="test",
                    source_path=f"/example/{name}",
                    file_name=name,
                    ext="txt",
                    size_bytes=file.stat().st_size,
                    sha256=digest,
                    status="applied",
                    target_rel_path="docs",
                    target_file_name=name,
                ))
            payload = {
                "version": 1,
                "content_review": True,
                "folder": "docs",
                "folders": [{"current_path": "docs", "suggested_folder_name": "docs"}],
            }
            for i, (relative, record_id, sha, reason) in enumerate((
                ("outside.txt", records[file.name], digest, "out-of-scope"),
                ("docs/note.txt", records[link.name], digest, "Index no longer matches"),
                ("docs/alias.txt", records[link.name], digest, "not a regular file"),
                ("docs/note.txt", records[file.name], "invalid", "Invalid review report"),
                ("docs/note.txt", records[file.name], digest, "File changed since review"),
            )):
                with self.subTest(relative=relative, reason=reason):
                    if reason == "File changed since review":
                        file.write_text("changed synthetic note")
                    report = base / f"review-{i}.json"
                    fs_safe.write_new_private_json(report, {**payload, "entries": [{
                        "current_path": relative, "record_id": record_id, "sha256": sha, "requires_review": True,
                    }]})
                    with (
                        mock.patch.object(common, "load_rules", return_value={}),
                        mock.patch.object(recognize, "recognize_files") as extract,
                        self.assertRaisesRegex(recognize.RecognitionError, reason),
                    ):
                        recognize.run_content_recognition(conn, {"vault_root": str(root)}, report)
                    extract.assert_not_called()


if __name__ == "__main__":
    unittest.main()
