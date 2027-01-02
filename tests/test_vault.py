"""Unit tests for the personal-vault-organizer core modules.

Exercises the contracts documented for `scripts.core.apply`, `scripts.core.bundle`,
`scripts.core.common`, `scripts.core.db`, `scripts.core.gdrive_audit`,
`scripts.core.naming`, and `scripts.core.plan`. Every fixture is
built inside a `tempfile.TemporaryDirectory`; no test may read or write real user data.

`bundle`, `gdrive_audit`, and `plan` were authored concurrently by other agents while this
file was written. Every call site below was cross-checked against each module as soon as it
appeared on disk; if any of them changes again afterward, a later verification pass should
re-run this suite and reconcile any mismatch.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import unicodedata
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from scripts.core import (
    apply,
    bundle,
    cli,
    common,
    db,
    dedup,
    file_dates,
    gdrive_audit,
    gdrive_import,
    naming,
    plan,
    scan,
    source_coverage,
)
from scripts.core import remove as remove_mod
from scripts.core.infra import fs_safe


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


def _build_plan_in_test_root(
    conn: Any, config: dict[str, Any], rules: dict[str, Any], media_filter: dict[str, Any], test_root: Path
) -> plan.PlanResult:
    """Keep generated planning reports inside the isolated test directory."""
    (test_root / "reports").mkdir(exist_ok=True)
    with patch.object(common, "get_repo_root", return_value=test_root):
        return plan.build_plan(conn, config, rules, media_filter)


class SelectedScanTests(unittest.TestCase):
    """Tests for narrowly scoped scans without touching real user data."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.conn = db.connect(self.root / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {"sources": [{"source_id": "work", "path": str(self.source), "enabled": True}]}

    def test_selected_file_scans_bundle_partner_only(self) -> None:
        doc = self.source / "draft.docx"
        pdf = self.source / "draft.pdf"
        unrelated = self.source / "other.pdf"
        for path in (doc, pdf, unrelated):
            path.write_text(path.name)
        result = scan.scan_selected_files(self.conn, self.config, "work", [doc, pdf])
        records = list(db.iter_all(self.conn))
        self.assertEqual({row.source_path for row in records}, {str(doc), str(pdf)})
        self.assertEqual(len({row.bundle_id for row in records}), 1)
        self.assertEqual(result["work"].files_seen, 2)

    def test_invalid_selection_does_not_index_other_files(self) -> None:
        doc = self.source / "valid.txt"
        doc.write_text("valid")
        with self.assertRaises(ValueError):
            scan.scan_selected_files(self.conn, self.config, "work", [doc, self.root / "outside.txt"])
        self.assertEqual(list(db.iter_all(self.conn)), [])

    def test_selecting_signature_includes_immutable_base(self) -> None:
        doc = self.source / "document.pdf"
        signature = self.source / "document.pdf.p7s"
        doc.write_text("document")
        signature.write_text("signature")
        scan.scan_selected_files(self.conn, self.config, "work", [signature])
        records = list(db.iter_all(self.conn))
        self.assertEqual({row.source_path for row in records}, {str(doc), str(signature)})
        self.assertTrue(all(row.is_signed_immutable for row in records))
        self.assertEqual(len({row.bundle_id for row in records}), 1)

    def test_scanning_pdf_signature_markers_preserves_bundle_names(self) -> None:
        """A new signed-marker PDF and its DOCX partner remain immutable during planning."""
        doc = self.source / "contract.docx"
        pdf = self.source / "contract.pdf"
        doc.write_bytes(b"document")
        pdf.write_bytes(b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        scan.scan_selected_files(self.conn, self.config, "work", [pdf])
        _build_plan_in_test_root(self.conn, self.config, {"categories": []}, _empty_media_filter(), self.root)
        records = list(db.iter_all(self.conn))
        self.assertEqual(len(records), 2)
        self.assertTrue(all(record.is_signed_immutable for record in records))
        self.assertTrue(all(record.target_file_name == record.file_name for record in records))

    def test_rejects_symlink_and_file_inside_opaque_bundle(self) -> None:
        doc = self.source / "file.txt"
        doc.write_text("content")
        link = self.source / "link.txt"
        link.symlink_to(doc)
        container = self.source / "signed.asice"
        container.mkdir()
        inside = container / "document.txt"
        inside.write_text("content")
        for path in (link, inside):
            with self.subTest(path=path), self.assertRaises(ValueError):
                scan.scan_selected_files(self.conn, self.config, "work", [path])
        self.assertEqual(list(db.iter_all(self.conn)), [])

    def test_new_bundle_partner_of_applied_file_is_rejected(self) -> None:
        doc = self.source / "draft.docx"
        doc.write_text("draft")
        scan.scan_selected_files(self.conn, self.config, "work", [doc])
        record = next(db.iter_all(self.conn))
        db.update_fields(self.conn, record.id, status="applied")
        pdf = self.source / "draft.pdf"
        pdf.write_text("pdf")
        with self.assertRaisesRegex(ValueError, "Bundle membership changed"):
            scan.scan_selected_files(self.conn, self.config, "work", [pdf])
        self.assertEqual(len(list(db.iter_all(self.conn))), 1)

    def test_cli_requires_source_for_selected_path(self) -> None:
        args = cli._build_parser().parse_args(["scan", "--path", str(self.source / "file.txt")])
        self.assertEqual(cli.cmd_scan(args, self.config, self.conn), 1)

    def test_shallow_scan_indexes_only_direct_files_and_explicit_recursive_roots(self) -> None:
        self.config["sources"][0]["recursive"] = False
        allowed = self.source / "Allowed Folder"
        nested = allowed / "subfolder"
        nested.mkdir(parents=True)
        excluded = self.source / "unlisted.asice"
        excluded.mkdir()
        self.config["sources"].append({"source_id": "work", "path": str(allowed), "enabled": True})
        document = self.source / "contract.pdf"
        signature = self.source / "contract.pdf.p7s"
        nested_file = nested / "notes.txt"
        for path in (document, signature, nested_file, excluded / "contents.txt"):
            path.write_text("fixture")
        (self.source / "link.txt").symlink_to(excluded / "contents.txt")

        with patch.object(bundle, "detect_bundles", wraps=bundle.detect_bundles) as detect:
            result = scan.scan_all(self.conn, self.config, only_source="work")

        records = {row.source_path: row for row in db.iter_all(self.conn)}
        self.assertEqual(result["work"].files_seen, 3)
        self.assertEqual(result["work"].errors, [])
        self.assertEqual(set(detect.call_args_list[0].args[0]), {document, signature})
        self.assertEqual(set(records), {str(document), str(signature), str(nested_file)})
        self.assertIsNotNone(records[str(document)].bundle_id)
        self.assertEqual(records[str(document)].bundle_id, records[str(signature)].bundle_id)

    def test_shallow_source_does_not_authorize_nested_selected_files(self) -> None:
        self.config["sources"][0]["recursive"] = False
        nested = self.source / "subfolder"
        nested.mkdir()
        document = nested / "notes.txt"
        document.write_text("fixture")

        with self.assertRaises(ValueError):
            scan.scan_selected_files(self.conn, self.config, "work", [document])
        self.assertEqual(list(db.iter_all(self.conn)), [])

        self.config["sources"].append({"source_id": "work", "path": str(nested), "enabled": True})
        result = scan.scan_selected_files(self.conn, self.config, "work", [document])
        self.assertEqual(result["work"].files_seen, 1)

    def test_mistyped_recursive_setting_fails_closed(self) -> None:
        self.config["sources"][0]["recursive"] = "false"
        (self.source / "notes.txt").write_text("fixture")

        with self.assertRaisesRegex(ValueError, "boolean 'recursive'"):
            scan.scan_all(self.conn, self.config, only_source="work")
        self.assertEqual(list(db.iter_all(self.conn)), [])


class SourceCoverageTests(unittest.TestCase):
    """Tests for the read-only check run before deleting originals on a source."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.docs = self.root / "Documents"
        self.vault = self.root / "vault"
        (self.docs / "bank").mkdir(parents=True)
        (self.docs / "private").mkdir()
        (self.vault / "_META").mkdir(parents=True)
        self.conn = db.connect(self.root / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {
            "vault_root": str(self.vault),
            "sources": [
                {"source_id": "home", "path": str(self.docs), "enabled": True, "recursive": False},
                {"source_id": "home", "path": str(self.docs / "bank"), "enabled": True},
            ],
        }
        self.report = self.root / "reports" / "coverage.json"

    def _check(self) -> source_coverage.CoverageResult:
        return source_coverage.check_source(self.conn, self.config, "home", self.report)

    def test_classifies_files_and_skips_unconfigured_subfolders(self) -> None:
        (self.docs / "root.pdf").write_bytes(b"kept")
        (self.vault / "Finance").mkdir()
        (self.vault / "Finance" / "renamed.pdf").write_bytes(b"kept")
        (self.docs / "bank" / "old.pdf").write_bytes(b"deleted on purpose")
        removed_sha = hashlib.sha256(b"deleted on purpose").hexdigest()
        origin_id = db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="work",
                source_path="/elsewhere/old.pdf",
                file_name="old.pdf",
                ext="pdf",
                size_bytes=18,
                sha256=removed_sha,
                target_rel_path="Finance",
                target_file_name="old.pdf",
                status="applied",
            ),
        )
        db.record_deleted_copy(self.conn, origin_id, removed_sha)
        (self.docs / "bank" / "._old.pdf").write_bytes(b"appledouble")
        (self.docs / "bank" / "new.pdf").write_bytes(b"never imported")
        (self.docs / "private" / "secret.pdf").write_bytes(b"out of scope")

        result = self._check()

        by_name = {Path(entry["source_path"]).name: entry for entry in result.entries}
        self.assertEqual(by_name["root.pdf"]["category"], source_coverage.IN_VAULT)
        self.assertEqual(by_name["root.pdf"]["vault_path"], "Finance/renamed.pdf")
        self.assertEqual(by_name["old.pdf"]["category"], source_coverage.REMOVED_FROM_VAULT)
        self.assertEqual(by_name["old.pdf"]["removed_vault_path"], "Finance/old.pdf")
        self.assertEqual(by_name["._old.pdf"]["category"], source_coverage.JUNK)
        self.assertEqual(by_name["new.pdf"]["category"], source_coverage.NOT_IN_VAULT)
        self.assertNotIn("secret.pdf", by_name)
        folders = {summary.folder: summary.deletable for summary in result.folders}
        self.assertEqual(folders, {".": True, "bank": False})
        self.assertEqual(self.report.stat().st_mode & 0o777, 0o600)

    def test_vault_meta_does_not_count_as_coverage(self) -> None:
        (self.docs / "root.pdf").write_bytes(b"only in meta")
        (self.vault / "_META" / "copy.pdf").write_bytes(b"only in meta")
        result = self._check()
        self.assertEqual(result.counts[source_coverage.NOT_IN_VAULT], 1)

    def test_changed_source_is_rehashed_instead_of_trusting_index(self) -> None:
        source = self.docs / "root.pdf"
        source.write_bytes(b"edited after scan")
        (self.vault / "stale.pdf").write_bytes(b"scanned version")
        created, modified = common.get_orig_dates(source)
        db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="home",
                source_path=str(source),
                file_name=source.name,
                ext="pdf",
                size_bytes=len(b"scanned version"),
                sha256=hashlib.sha256(b"scanned version").hexdigest(),
                created_at_orig=created,
                modified_at_orig=modified,
            ),
        )
        result = self._check()
        self.assertEqual(result.entries[0]["category"], source_coverage.NOT_IN_VAULT)

    def test_existing_report_is_not_overwritten(self) -> None:
        self.report.parent.mkdir()
        self.report.write_text("keep")
        with self.assertRaises(source_coverage.SourceCoverageError):
            self._check()
        self.assertEqual(self.report.read_text(), "keep")


class RemoveTests(unittest.TestCase):
    """Tests for `scripts.core.remove.remove_file`."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / "vault"
        self.folder = self.vault / "Finance"
        self.folder.mkdir(parents=True)
        self.source_file = self.root / "orig.pdf"
        self.source_file.write_bytes(b"receipt bytes")
        self.vault_file = self.folder / "receipt.pdf"
        self.vault_file.write_bytes(b"receipt bytes")
        self.sha256 = hashlib.sha256(b"receipt bytes").hexdigest()
        self.conn = db.connect(self.root / "index.db")
        self.addCleanup(self.conn.close)
        self.config = {"vault_root": str(self.vault)}
        self.record_id = db.upsert_file_record(
            self.conn,
            db.FileRecord(
                source_id="personal_mac",
                source_path=str(self.source_file),
                file_name="orig.pdf",
                ext="pdf",
                size_bytes=len(b"receipt bytes"),
                sha256=self.sha256,
                target_rel_path="Finance",
                target_file_name="receipt.pdf",
                status="applied",
            ),
        )

    def test_dry_run_and_execute_tombstone_and_preserve_source(self) -> None:
        dry = remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=False)
        self.assertFalse(dry.executed)
        self.assertEqual(dry.record_id, self.record_id)
        self.assertTrue(self.vault_file.exists())

        done = remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)
        self.assertTrue(done.executed)
        self.assertFalse(self.vault_file.exists())
        self.assertTrue(self.source_file.exists())
        row = self.conn.execute("SELECT status FROM files WHERE id = ?", (self.record_id,)).fetchone()
        self.assertEqual(row[0], "suppressed")
        tomb = self.conn.execute("SELECT sha256 FROM suppressed_content WHERE sha256 = ?", (self.sha256,)).fetchone()
        self.assertIsNotNone(tomb)

    def test_refuses_protected_and_source_original_and_changed_files(self) -> None:
        db.update_fields(self.conn, self.record_id, is_signed_immutable=True)
        with self.assertRaises(remove_mod.RemoveError):
            remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)

        db.update_fields(self.conn, self.record_id, is_signed_immutable=False, source_path=str(self.vault_file))
        with self.assertRaises(remove_mod.RemoveError):
            remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)

        db.update_fields(self.conn, self.record_id, source_path=str(self.source_file))
        self.vault_file.write_bytes(b"modified")
        with self.assertRaises(remove_mod.RemoveError):
            remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)
        self.assertTrue(self.vault_file.exists())

    def test_root_level_applied_file_is_found_and_root_directory_units_are_protected(self) -> None:
        """Records with `target_rel_path="."` match root-level vault paths."""
        (self.vault / "root.pdf").write_bytes(b"root bytes")
        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="personal_mac", source_path=str(self.root / "root-src.pdf"), file_name="root.pdf", ext="pdf",
            size_bytes=10, sha256=hashlib.sha256(b"root bytes").hexdigest(),
            target_rel_path=".", target_file_name="root.pdf", status="applied",
        ))
        plan = remove_mod.remove_file(self.conn, self.config, "root.pdf", execute=False)
        self.assertEqual(plan.rel_path, "root.pdf")

        (self.vault / "Unit").mkdir()
        (self.vault / "Unit" / "inner.pdf").write_bytes(b"inner")
        db.upsert_file_record(self.conn, db.FileRecord(
            source_id="personal_mac", source_path=str(self.root / "Unit"), file_name="Unit", ext="",
            size_bytes=5, sha256="d" * 64, target_rel_path=".", target_file_name="Unit", status="applied",
        ))
        with self.assertRaisesRegex(remove_mod.RemoveError, "indexed directory unit"):
            remove_mod.remove_file(self.conn, self.config, "Unit/inner.pdf", execute=False)

    def test_failed_index_commit_restores_file(self) -> None:
        """A database failure after staging leaves the vault copy and index unchanged."""
        with (
            patch.object(remove_mod.db, "suppress_deleted_content", side_effect=sqlite3.OperationalError("disk I/O")),
            self.assertRaisesRegex(remove_mod.RemoveError, "left unchanged"),
        ):
            remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)
        self.assertEqual(self.vault_file.read_bytes(), b"receipt bytes")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["receipt.pdf"])
        row = self.conn.execute("SELECT status FROM files WHERE id = ?", (self.record_id,)).fetchone()
        self.assertEqual(row[0], "applied")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM suppressed_content").fetchone())

    def test_incomplete_restore_reports_hidden_recovery_path(self) -> None:
        """When rollback cannot restore a hidden file, the error exposes its recovery path."""
        def fail_with_concurrent_file(_conn: object) -> int:
            self.vault_file.write_bytes(b"concurrent file")
            raise sqlite3.OperationalError("disk I/O")

        with (
            patch.object(remove_mod.db, "suppress_deleted_content", side_effect=fail_with_concurrent_file),
            self.assertRaises(remove_mod.RemoveError) as ctx,
        ):
            remove_mod.remove_file(self.conn, self.config, "Finance/receipt.pdf", execute=True)

        message = str(ctx.exception)
        self.assertIn("rollback was incomplete", message)
        self.assertNotIn("left unchanged", message)
        hidden = [p for p in self.folder.iterdir() if p.name.startswith(".receipt.pdf.pending-delete-")]
        self.assertEqual(len(hidden), 1)
        self.assertIn(str(self.vault_file), message)
        self.assertIn(str(hidden[0]), message)
        self.assertEqual(hidden[0].read_bytes(), b"receipt bytes")
        self.assertEqual(self.vault_file.read_bytes(), b"concurrent file")

    def test_refuses_traversal_meta_and_unindexed(self) -> None:
        (self.vault / "_META").mkdir()
        (self.vault / "_META" / "vault.db").write_bytes(b"db")
        (self.folder / "unindexed.pdf").write_bytes(b"x")
        for bad in ("../orig.pdf", "_META/vault.db", "Finance/unindexed.pdf", "/etc/passwd"):
            with self.subTest(path=bad), self.assertRaises(remove_mod.RemoveError):
                remove_mod.remove_file(self.conn, self.config, bad, execute=False)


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

    def test_detached_signed_pdf_keeps_its_docx_partner(self) -> None:
        """A detached PDF signature cannot split the associated DOCX/PDF pair."""
        docx = self.root / "contract.docx"
        docx.write_bytes(b"document")
        pdf = self.root / "contract.pdf"
        pdf.write_bytes(b"%PDF-1.7")
        signature = self.root / "contract.pdf.p7s"
        signature.write_bytes(b"signature")
        bundles = self._detect()
        self.assertTrue(bundles[pdf].is_signed_immutable)
        self.assertEqual(set(bundles[pdf].members), {docx, pdf, signature})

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

    def test_pdf_signature_markers_protect_pdf_and_docx_pair(self) -> None:
        """A PDF with signature markers makes its matching DOCX immutable too."""
        docx = self.root / "contract.docx"
        docx.write_bytes(b"document")
        pdf = self.root / "contract.pdf"
        pdf.write_bytes(b"%PDF-1.7\n/ByteRange [0 1 2 3]")
        bundles = self._detect()
        self.assertTrue(bundles[pdf].is_signed_immutable)
        self.assertEqual(bundles[pdf].bundle_type, "signed_pdf")
        self.assertEqual(set(bundles[pdf].members), {docx, pdf})
        self.assertEqual(bundles[docx], bundles[pdf])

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

    def test_adoc_archive_is_immutable_but_plain_asciidoc_is_not(self) -> None:
        """Signed ADOC containers must not make ordinary AsciiDoc immutable."""
        archive = self.root / "signed.adoc"
        with zipfile.ZipFile(archive, "w") as file:
            file.writestr("META-INF/signatures.xml", b"fixture")
        text = self.root / "notes.adoc"
        text.write_text("= Notes\n")
        bundles = self._detect()
        self.assertTrue(bundles[archive].is_signed_immutable)
        self.assertEqual(bundles[archive].bundle_type, "adoc_file")
        self.assertNotIn(text, bundles)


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
    _NATIVE_ENTRY = {
        "Path": "Flat/Plan",
        "Name": "Plan",
        "ID": "doc-1",
        "MimeType": "application/vnd.google-apps.document",
        "ModTime": "2020-03-10T18:38:19.628Z",
    }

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

    def test_audit_reports_refuse_symlinked_report_directory(self) -> None:
        """Audit reports are not written through a symlinked `reports/audit` directory."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (base / "reports").mkdir()
            (base / "reports" / "audit").symlink_to(outside, target_is_directory=True)
            classified = gdrive_audit.ClassifiedEntries()
            report_path = patch.object(
                gdrive_audit.common, "report_path", side_effect=lambda sub, name: base / "reports" / sub / name
            )
            with report_path, self.assertRaises(OSError):
                gdrive_audit.write_gdrive_audit_reports(classified, {})
            self.assertEqual(list(outside.iterdir()), [])

            (base / "reports" / "audit").unlink()
            with report_path:
                csv_path, html_path = gdrive_audit.write_gdrive_audit_reports(classified, {})
            self.assertEqual(csv_path.read_bytes(), ",".join(gdrive_audit._REPORT_HEADER).encode() + b"\r\n")
            self.assertIn("Google Drive legacy audit", html_path.read_text(encoding="utf-8"))

    def test_native_export_gets_drive_modification_date(self) -> None:
        def fake_export(args: list[str]) -> None:
            self.assertEqual(args[1:4], ["copyto", "--drive-export-formats=docx", "remote:Flat/Plan"])
            Path(args[4]).write_bytes(b"exported")

        expected = datetime.fromisoformat("2020-03-10T18:38:19.628+00:00")
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            with (
                patch.object(gdrive_audit, "_run_rclone_copy", side_effect=fake_export),
                patch.object(common, "set_birthtime", return_value=True) as set_birthtime,
            ):
                self.assertTrue(gdrive_audit._export_native_entry(self._NATIVE_ENTRY, "remote", staging))

            exported = staging / "Flat" / "Plan.docx"
            self.assertAlmostEqual(exported.stat().st_mtime, expected.timestamp(), places=3)
            set_birthtime.assert_called_once_with(exported, expected)
            sidecar = json.loads(exported.with_suffix(".docx.json").read_text())
            self.assertEqual(sidecar["name"], "Plan")
            self.assertEqual(sidecar["modifiedTime"], self._NATIVE_ENTRY["ModTime"])

    def test_native_exports_reject_unsafe_listing_values_before_transfer(self) -> None:
        """Both the source path and the local export name must be valid."""
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            for overrides in ({"Name": "../outside"}, {"Name": "nested/name"}, {"Path": "../outside"}):
                with self.subTest(overrides=overrides):
                    warnings: list[str] = []
                    with patch.object(gdrive_audit, "_run_rclone_copy") as copy:
                        self.assertFalse(gdrive_audit._export_native_entry(
                            self._NATIVE_ENTRY | overrides, "remote", staging, warnings=warnings
                        ))
                    copy.assert_not_called()
                    self.assertIn("Drive listing", warnings[0])
            self.assertFalse(staging.exists())

    def test_native_export_refuses_symlinked_staging_paths(self) -> None:
        """Links to a staging directory, exported file or sidecar stop the transfer."""
        for link_path in ("staging", "staging/Flat/Plan.docx", "staging/Flat/Plan.docx.json"):
            with self.subTest(link_path=link_path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                outside = root / "outside"
                outside.mkdir()
                original = outside / "original"
                original.write_text("unchanged")
                link = root / link_path
                link.parent.mkdir(parents=True, exist_ok=True)
                is_directory = link.name == "staging"
                link.symlink_to(outside if is_directory else original, target_is_directory=is_directory)
                warnings: list[str] = []
                with patch.object(gdrive_audit, "_run_rclone_copy") as copy:
                    self.assertFalse(gdrive_audit._export_native_entry(
                        self._NATIVE_ENTRY, "remote", root / "staging", warnings=warnings
                    ))
                copy.assert_not_called()
                self.assertEqual(len(warnings), 1)
                self.assertEqual(list(outside.iterdir()), [original])
                self.assertEqual(original.read_text(), "unchanged")

    def test_native_export_checks_the_output_before_stamping(self) -> None:
        """A non-regular transfer result is neither dated nor given a sidecar."""
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"

            def fake_export(args: list[str]) -> None:
                Path(args[4]).mkdir()

            with (
                patch.object(gdrive_audit, "_run_rclone_copy", side_effect=fake_export),
                patch.object(common, "set_file_times") as stamp,
            ):
                self.assertFalse(gdrive_audit._export_native_entry(self._NATIVE_ENTRY, "remote", staging))
            stamp.assert_not_called()
            self.assertFalse((staging / "Flat" / "Plan.docx.json").exists())

    def test_binary_download_refuses_a_symlinked_output_directory(self) -> None:
        """Binary downloads use the same staging guard as native exports."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            outside = root / "outside"
            outside.mkdir()
            staging.symlink_to(outside, target_is_directory=True)
            entry = {"Path": "Flat/document.pdf"}
            with patch.object(gdrive_audit, "_run_rclone_copy") as copy:
                self.assertFalse(gdrive_audit._copy_binary_entry(entry, "remote", staging))
            copy.assert_not_called()
            self.assertFalse((outside / "Flat").exists())


class GdriveImportTests(unittest.TestCase):
    """Tests for `scripts.core.gdrive_import`."""

    _BINARY = b"scan bytes"

    def _fake_rclone(self, calls: list[list[str]]):
        binary_md5 = hashlib.md5(self._BINARY).hexdigest()
        listing = [
            {"Path": "a/scan.pdf", "Name": "scan.pdf", "Size": len(self._BINARY), "ModTime": "2020-01-02T03:04:05Z",
             "Hashes": {"md5": binary_md5}},
            {"Path": "Plan.docx", "Name": "Plan.docx", "Size": -1, "ModTime": "2020-03-10T18:38:19.628Z", "Hashes": {}},
        ]

        def run(args: list[str]) -> str:
            calls.append(args)
            if args[1] == "lsjson" and "--stat" in args:
                if args[4].endswith("Doc"):
                    return json.dumps({"Path": "Doc.xlsx", "Name": "Doc.xlsx", "Size": -1, "ModTime": "2022-09-29T06:36:50Z"})
                return json.dumps({"Path": "", "Name": "", "IsDir": True})
            if args[1] == "lsjson":
                return json.dumps(listing)
            dest = Path(args[3])
            contents = {"a/scan.pdf": self._BINARY, "Plan.docx": b"docx", "Doc.xlsx": b"xlsx"}
            names = Path(args[args.index("--files-from-raw") + 1]).read_text().splitlines()
            expected = ["a/scan.pdf", "Plan.docx"] if args[2] == "remote:Flat" else ["Doc.xlsx"]
            self.assertEqual(names, expected)
            for name in names:
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    target.write_bytes(contents[name])
            return ""

        return run

    def test_import_verifies_binaries_and_dates_google_exports(self) -> None:
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            dest_root = Path(tmp) / "inbox" / "batch"
            with (
                patch.object(gdrive_import, "_run_rclone", side_effect=self._fake_rclone(calls)),
                patch.object(common, "set_birthtime", return_value=True),
            ):
                import_plan = gdrive_import.build_import_plan("remote", ["Flat", "Journeys/Doc"], dest_root)
                ledger = gdrive_import.execute_import(import_plan, "remote", Path(tmp) / "ledger.json")

            self.assertEqual([entry["verified"] for entry in ledger], [True, True, True])
            self.assertEqual(
                [entry["kind"] for entry in ledger], ["binary", "google_native", "google_native"]
            )
            doc = dest_root / "Journeys" / "Doc.xlsx"
            self.assertEqual(doc.stat().st_mtime, datetime.fromisoformat("2022-09-29T06:36:50+00:00").timestamp())
            self.assertEqual((Path(tmp) / "ledger.json").stat().st_mode & 0o777, 0o600)
            copies = [args for args in calls if args[1] == "copy"]
            self.assertTrue(all("--ignore-existing" in args for args in copies))
            self.assertTrue(all("--files-from-raw" in args for args in copies))

    def test_import_flags_existing_different_file_and_duplicate_drive_names(self) -> None:
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            dest_root = Path(tmp) / "inbox"
            (dest_root / "Flat" / "a").mkdir(parents=True)
            (dest_root / "Flat" / "a" / "scan.pdf").write_bytes(b"older local edit")
            with patch.object(gdrive_import, "_run_rclone", side_effect=self._fake_rclone(calls)):
                import_plan = gdrive_import.build_import_plan("remote", ["Flat"], dest_root)
                import_plan.items[1].duplicate_name = True
                with patch.object(common, "set_birthtime", return_value=True):
                    ledger = gdrive_import.execute_import(import_plan, "remote", Path(tmp) / "ledger.json")

            self.assertEqual([entry["verified"] for entry in ledger], [False, False])
            self.assertEqual((dest_root / "Flat" / "a" / "scan.pdf").read_bytes(), b"older local edit")

    def test_rejects_parent_segments(self) -> None:
        with self.assertRaises(gdrive_import.GdriveImportError):
            gdrive_import.build_import_plan("remote", ["../x"], Path("/unused"))

    def test_rejects_unsafe_paths_returned_by_drive(self) -> None:
        """Both recursive listings and single-file metadata are untrusted."""
        for is_dir, name in ((True, "../outside.pdf"), (True, "/absolute.pdf"),
                             (True, "file.pdf\nsecond.pdf"), (False, "nested/name.pdf")):
            with self.subTest(is_dir=is_dir, name=name):
                responses = (
                    [json.dumps({"IsDir": True}), json.dumps([{"Path": name}])]
                    if is_dir else [json.dumps({"Name": name})]
                )
                with patch.object(gdrive_import, "_run_rclone", side_effect=responses) as rclone:
                    with self.assertRaisesRegex(gdrive_import.GdriveImportError, "Drive listing"):
                        gdrive_import.build_import_plan("remote", ["selection"], Path("/unused"))
                self.assertTrue(all(call.args[0][1] == "lsjson" for call in rclone.call_args_list))

    def test_refuses_symlinked_import_destinations_before_copying(self) -> None:
        """Reject links above the import root and at planned descendant paths."""
        for link_path in ("inbox", "inbox/batch/Flat/a", "inbox/batch/Flat/a/scan.pdf"):
            with self.subTest(link_path=link_path), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                outside = root / "outside"
                outside.mkdir()
                original = outside / "original.pdf"
                original.write_bytes(b"untouched")
                link = root / link_path
                link.parent.mkdir(parents=True, exist_ok=True)
                is_file = link.suffix == ".pdf"
                link.symlink_to(original if is_file else outside, target_is_directory=not is_file)
                calls: list[list[str]] = []
                with patch.object(gdrive_import, "_run_rclone", side_effect=self._fake_rclone(calls)):
                    import_plan = gdrive_import.build_import_plan("remote", ["Flat"], root / "inbox" / "batch")
                    with self.assertRaisesRegex(gdrive_import.GdriveImportError, "unsafe destination"):
                        gdrive_import.execute_import(import_plan, "remote", root / "ledger.json")
                self.assertFalse(any(cmd[1] == "copy" for cmd in calls))
                self.assertEqual(list(outside.iterdir()), [original])
                self.assertEqual(original.read_bytes(), b"untouched")

    def test_verification_does_not_date_a_symlink_target(self) -> None:
        """A symlink found after copying is not accepted as a native export."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            outside = root / "original.xlsx"
            outside.write_bytes(b"untouched")

            def run(args: list[str]) -> str:
                if args[1] == "lsjson":
                    return json.dumps({"Name": "Doc.xlsx", "Size": -1, "ModTime": "2022-09-29T06:36:50Z"})
                (Path(args[3]) / "Doc.xlsx").symlink_to(outside)
                return ""

            with (
                patch.object(gdrive_import, "_run_rclone", side_effect=run),
                patch.object(common, "set_file_times") as set_times,
            ):
                import_plan = gdrive_import.build_import_plan("remote", ["Doc"], root / "inbox")
                (entry,) = gdrive_import.execute_import(import_plan, "remote", root / "ledger.json")
            self.assertFalse(entry["verified"])
            self.assertIn("symlink", entry["note"])
            set_times.assert_not_called()


class SetDateTests(unittest.TestCase):
    """Tests for `scripts.core.file_dates.set_indexed_file_date`."""

    def test_sets_file_and_index_dates_only_on_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault_root = Path(tmp) / "vault"
            (vault_root / "04_MEDICAL").mkdir(parents=True)
            target = vault_root / "04_MEDICAL" / "result.pdf"
            target.write_bytes(b"pdf")
            config = {"vault_root": str(vault_root)}
            conn = db.connect(Path(tmp) / "vault.db")
            try:
                record_id = db.upsert_file_record(conn, db.FileRecord(
                    source_id="inbox", source_path="/src/result.pdf", file_name="result.pdf", ext="pdf",
                    size_bytes=3, sha256="b" * 64, md5="c" * 32, created_at_orig="2026-12-27T21:43:00",
                    modified_at_orig="2026-12-27T21:43:00", target_rel_path="04_MEDICAL",
                    target_file_name="result.pdf", status="applied",
                ))
                when = datetime(2021, 1, 25, 18, 49, 21)
                with patch.object(common, "set_birthtime", return_value=True):
                    file_dates.set_indexed_file_date(conn, config, "04_MEDICAL/result.pdf", when, execute=False)
                    self.assertEqual(db.get_by_id(conn, record_id).modified_at_orig, "2026-12-27T21:43:00")
                    file_dates.set_indexed_file_date(conn, config, "04_MEDICAL/result.pdf", when, execute=True)

                self.assertEqual(target.stat().st_mtime, when.timestamp())
                self.assertEqual(db.get_by_id(conn, record_id).modified_at_orig, when.isoformat())
                with self.assertRaises(file_dates.SetDateError):
                    file_dates.set_indexed_file_date(conn, config, "../vault.db", when, execute=False)
                (vault_root / "alias").symlink_to(vault_root / "04_MEDICAL", target_is_directory=True)
                before = target.stat().st_mtime
                with patch.object(common, "set_file_times") as set_times:
                    with self.assertRaises(file_dates.SetDateError):
                        file_dates.set_indexed_file_date(
                            conn, config, "alias/result.pdf", datetime(2000, 1, 1), execute=True
                        )
                    set_times.assert_not_called()
                self.assertEqual(target.stat().st_mtime, before)
            finally:
                conn.close()


    def test_failed_index_update_restores_file_dates(self) -> None:
        """A failing index update puts the original file timestamps back."""
        with tempfile.TemporaryDirectory() as tmp:
            vault_root = Path(tmp) / "vault"
            vault_root.mkdir()
            target = vault_root / "result.pdf"
            target.write_bytes(b"pdf")
            os.utime(target, (1_600_000_000, 1_600_000_000))
            conn = db.connect(Path(tmp) / "vault.db")
            try:
                record_id = db.upsert_file_record(conn, db.FileRecord(
                    source_id="inbox", source_path="/src/result.pdf", file_name="result.pdf", ext="pdf",
                    size_bytes=3, sha256="b" * 64, md5="c" * 32, created_at_orig="2020-09-13T15:26:40",
                    modified_at_orig="2020-09-13T15:26:40", target_rel_path=".",
                    target_file_name="result.pdf", status="applied",
                ))
                with (
                    patch.object(common, "set_birthtime", return_value=False),
                    patch.object(db, "update_fields", side_effect=sqlite3.OperationalError("disk I/O error")),
                    self.assertRaises(sqlite3.OperationalError),
                ):
                    file_dates.set_indexed_file_date(
                        conn, {"vault_root": str(vault_root)}, "result.pdf", datetime(2001, 2, 3), execute=True
                    )
                self.assertEqual(target.stat().st_mtime, 1_600_000_000)
                self.assertEqual(db.get_by_id(conn, record_id).modified_at_orig, "2020-09-13T15:26:40")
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
                    "target_rel_path": "02_FINANCE_AND_TAX/05_Receipts_and_Invoices",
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

        self.assertEqual(matched.target_rel_path, "02_FINANCE_AND_TAX/05_Receipts_and_Invoices")
        self.assertEqual(unmatched.target_rel_path, "99_QUARANTINE_AND_REVIEW")
        self.assertEqual(unmatched.classification_source, "needs_llm")

    def test_bulgarian_dossier_rules_match_only_specific_direct_children(self) -> None:
        """Precise dossier names route correctly without capturing unrelated files."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        base = "01_IDENTITY_AND_PERSONAL/02_Bulgaria_EU"
        cases = {
            "AmbassyReceipt.pdf": "01_Blue_Card/05_Fees_and_Receipts",
            "2026-07-01_Blue Card Fee Receipt.pdf": "01_Blue_Card/05_Fees_and_Receipts",
            "transferReceiptCourtAppeal.pdf": "01_Blue_Card/05_Fees_and_Receipts",
            "Молба_signed.pdf": "01_Blue_Card/04_Correspondence",
            "Възражение_Миграция_28072026.docx": "01_Blue_Card/04_Correspondence",
            "Разпореждане.pdf": "01_Blue_Card/04_Correspondence",
            "BGVisaD.pdf": "01_Blue_Card/02_Visa_D",
            "VisaDForm.docx": "01_Blue_Card/02_Visa_D",
            "Blue_Card_Back.heic": "01_Blue_Card/03_Issued_Card",
        }
        for name, folder in cases.items():
            with self.subTest(name=name):
                result = plan.classify_file(f"/Users/example/Documents/docs/bc/{name}", name, rules, {})
                self.assertEqual(result.target_rel_path, f"{base}/{folder}")
                self.assertTrue(result.override_learned_route)

        for path in (
            "/Users/example/Documents/docs/bc/pension/AmbassyReceipt.pdf",
            "/Users/example/Documents/docs/bc/nra/Молба.pdf",
            "/Users/example/Documents/docs/bc/auto/BGVisaD.pdf",
            "/Users/example/Documents/docs/other/AmbassyReceipt.pdf",
            "/Users/example/Documents/docs/bc/AmbassyReceipt_template.pdf",
            "/Users/example/Documents/docs/bc/Молба_receipt.pdf",
            "/Users/example/Documents/docs/bc/Blue Card Fee Receipt.pdf.zip",
        ):
            with self.subTest(path=path):
                result = plan.classify_file(path, Path(path).name, rules, {})
                self.assertFalse(result.override_learned_route)
                self.assertNotIn(result.target_rel_path, {f"{base}/{folder}" for folder in cases.values()})

    def test_precise_rule_takes_priority_over_learned_route(self) -> None:
        """Explicit narrow rules beat learned routes without moving applied files."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        rules["categories"].append({
            "id": "dossier_fallback", "patterns": [r"/docs/bc/"],
            "target_rel_path": "identity/fallback", "media_class": "document",
        })
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            conn = db.connect(root / "test.db")
            self.addCleanup(conn.close)
            source = root / "docs" / "bc"
            for name, status, target, classification in (
                ("previous.pdf", "applied", "identity/previous", "manual"),
                ("BGVisaD.pdf", "scanned", None, None),
                ("unclear.pdf", "scanned", None, None),
            ):
                db.upsert_file_record(conn, db.FileRecord(
                    source_id="test", source_path=str(source / name), file_name=name,
                    ext="pdf", size_bytes=1, sha256=name, status=status,
                    target_rel_path=target, target_file_name=name if target else None,
                    classification_source=classification,
                ))
            _build_plan_in_test_root(conn, {}, rules, _empty_media_filter(), root)
            records = {record.file_name: record for record in db.iter_all(conn)}
            self.assertEqual(
                (records["BGVisaD.pdf"].target_rel_path, records["BGVisaD.pdf"].classification_source),
                ("01_IDENTITY_AND_PERSONAL/02_Bulgaria_EU/01_Blue_Card/02_Visa_D", "rule"),
            )
            self.assertEqual(
                (records["unclear.pdf"].target_rel_path, records["unclear.pdf"].classification_source),
                ("identity/previous", "learned"),
            )
            self.assertEqual(
                (records["previous.pdf"].target_rel_path, records["previous.pdf"].status),
                ("identity/previous", "applied"),
            )

    def test_military_documents_are_routed_for_composed_and_macos_names(self) -> None:
        """Explicit military documents are separated without capturing other sources."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        name = "Військово-обліковий документ.pdf"
        target = "01_IDENTITY_AND_PERSONAL/07_Military_Records_UA/01_Records_and_Certificates"
        for folder in ("army", "bc"):
            for candidate in (name, unicodedata.normalize("NFD", name)):
                with self.subTest(folder=folder, name=candidate):
                    result = plan.classify_file(f"/Users/example/docs/{folder}/{candidate}", candidate, rules, {})
                    self.assertEqual(result.target_rel_path, target)
                    self.assertTrue(result.override_learned_route)
        name = "Заява.pdf"
        result = plan.classify_file(f"/Users/example/docs/army/{name}", name, rules, {})
        self.assertEqual(result.target_rel_path, "01_IDENTITY_AND_PERSONAL/07_Military_Records_UA")
        self.assertFalse(result.override_learned_route)
        result = plan.classify_file(f"/Users/example/docs/bc/nra/{name}", name, rules, {})
        self.assertNotEqual(result.target_rel_path, target)

    def test_finance_rules_are_specific_to_reviewed_formats_and_locations(self) -> None:
        """Only unambiguous exports override existing source-folder routes."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        base = "02_FINANCE_AND_TAX"
        cases = {
            "/Users/example/Documents/docs/bc/0000000000_000000000000_info_tk01.pdf":
                f"{base}/06_Pension_and_Social/01_UA",
            "/Users/example/Documents/bank/medical/0000000000_000000000000_ok5.pdf":
                f"{base}/06_Pension_and_Social/01_UA",
            "/Users/example/Documents/docs/bc/pension/social_security_Prilojenie19.pdf":
                f"{base}/06_Pension_and_Social/02_BG",
            "/Users/example/Downloads/20250127_IBAN_Report_00000000-0000-0000-0000-000000000000_1.pdf":
                f"{base}/01_Banks/01_example_bank_g/03_Account_Details",
            "/Users/example/Documents/bank/Example_Bank_A/account-statement_2023-08-31.pdf":
                f"{base}/01_Banks/08_Example_Bank_A/01_Statements",
            "/Users/example/Documents/bank/Example_Bank_G/BG12TEST0000000000 - 01.01.2026 - 31.03.2026.pdf":
                f"{base}/01_Banks/01_example_bank_g/01_Statements",
            "/Users/example/Documents/bank/Example_Bank_A/transaction-confirmation-report_en-gb_abcdef.pdf":
                f"{base}/01_Banks/08_Example_Bank_A/02_Account_Documents",
            "/Users/example/Documents/other/invoiceAmazon.pdf":
                f"{base}/05_Receipts_and_Invoices/02_Amazon",
        }
        for path, target in cases.items():
            with self.subTest(path=path):
                result = plan.classify_file(path, Path(path).name, rules, {})
                self.assertEqual(result.target_rel_path, target)
                self.assertTrue(result.override_learned_route)

        for path in (
            "/Users/example/Documents/family/0000000000_000000000000_ok5.pdf",
            "/Users/example/Documents/docs/bc/pension/unknown_pension.pdf",
            "/Users/example/Documents/family/IBAN_Report_00000000-0000-0000-0000-000000000000_1.pdf",
            "/Users/example/Documents/docs/delo/Amazon_invoice.pdf",
            "/Users/example/Downloads/Amazon_employment_contract.pdf",
            "/Users/example/Documents/bank/Example_Bank_A/account-statement_2023.pdf.asice.zip",
            "/Users/example/Documents/bank/Example_Bank_A/complaint.pdf",
        ):
            with self.subTest(path=path):
                result = plan.classify_file(path, Path(path).name, rules, {})
                self.assertFalse(result.override_learned_route)

    def test_tax_rules_use_country_subfolders(self) -> None:
        """Country-specific tax rules target the unified tax branch."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        cases = {
            "/Users/example/docs/ФОП/return.pdf": "02_FINANCE_AND_TAX/03_Taxes/01_UA",
            "/Users/example/docs/НАП/return.pdf": "02_FINANCE_AND_TAX/03_Taxes/02_BG",
        }
        for path, target in cases.items():
            with self.subTest(path=path):
                result = plan.classify_file(path, Path(path).name, rules, {})
                self.assertEqual(result.target_rel_path, target)

    def test_osbb_rule_requires_both_property_and_association(self) -> None:
        """Only explicit association documents for the property reach its OSBB folder."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        target = "03_PROPERTY_AND_AUTO/01_PropertyA/05_OSMD"
        for path in ("/example/propertya/ОСББ/протокол.pdf", "/example/propertya/ОСМД/решение.pdf"):
            result = plan.classify_file(path, Path(path).name, rules, {})
            self.assertEqual(result.target_rel_path, target)
            self.assertTrue(result.override_learned_route)
        for path in (
            "/example/propertya/ownership.pdf", "/example/propertyb/ОСББ/протокол.pdf",
            "/example/propertya/ОСББпроект.pdf",
        ):
            result = plan.classify_file(path, Path(path).name, rules, {})
            self.assertNotEqual(result.target_rel_path, target)

    def test_credit_reports_require_specific_export_names_and_location(self) -> None:
        """Credit reports route by country without capturing other files."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        base = "02_FINANCE_AND_TAX/07_Credit_History"
        cases = {
            "/Users/example/Documents/bank/credit_bureau2025_score.pdf": "01_UA",
            "/Users/example/Documents/bank/report_cr_0000000000_00000000.pdf": "01_UA",
            "/Users/example/Documents/bank/кредитное_бюро довідка copy.pdf": "01_UA",
            "/Users/example/Documents/bank/example_credit_register.pdf": "02_BG",
        }
        for path, country in cases.items():
            with self.subTest(path=path):
                result = plan.classify_file(path, Path(path).name, rules, {})
                self.assertEqual(result.target_rel_path, f"{base}/{country}")
                self.assertTrue(result.override_learned_route)
        for path in (
            "/Users/example/Downloads/credit_bureau2025_score.pdf",
            "/Users/example/Documents/bank/report_cr_notes.pdf",
        ):
            result = plan.classify_file(path, Path(path).name, rules, {})
            self.assertNotIn(result.target_rel_path, {f"{base}/01_UA", f"{base}/02_BG"})

    def test_Example_Payment_Provider_statement_rule_does_not_match_other_Example_Payment_Provider_documents(self) -> None:
        """Only recognized Example_Payment_Provider statement exports use the Example_Payment_Provider statement folder."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        for name in ("Example_Payment_Provider Statement 06 2024.pdf", "Example_Payment_ProviderStatementApril2026.pdf"):
            result = plan.classify_file(f"/Users/example/Downloads/{name}", name, rules, {})
            self.assertEqual(result.target_rel_path, "02_FINANCE_AND_TAX/01_Banks/02_Example_Payment_Provider/01_Statements")
        result = plan.classify_file("/Users/example/Downloads/Example_Payment_Provider contract.pdf", "Example_Payment_Provider contract.pdf", rules, {})
        self.assertNotEqual(result.target_rel_path, "02_FINANCE_AND_TAX/01_Banks/02_Example_Payment_Provider/01_Statements")

    def test_recovery_code_and_key_dat_are_not_sent_to_llm(self) -> None:
        """Known recovery-code and key-file names are marked sensitive."""
        rules = common.load_yaml(Path(__file__).resolve().parents[1] / "config" / "rules.example.yaml")
        for name in ("FinanzOnline_Wiederherstellungscode.pdf", "Key-6.dat"):
            with self.subTest(name=name):
                result = plan.classify_file(f"/Users/example/Documents/bank/{name}", name, rules, {})
                self.assertEqual(result.security_flag, "never_send_to_llm")

    def test_rule_rejects_non_boolean_learned_route_override(self) -> None:
        """Misconfigured precedence must not silently change routing."""
        rules = {"categories": [{
            "id": "invalid", "patterns": ["example"], "target_rel_path": "identity",
            "media_class": "document", "override_learned_route": "true",
        }]}
        with self.assertRaisesRegex(ValueError, "non-boolean"):
            plan.classify_file("/example/a.pdf", "a.pdf", rules, {})


class FolderDuplicateTests(unittest.TestCase):
    """Tests for re-imported directory rows that already exist in the vault."""

    def test_planned_folder_matching_applied_tree_becomes_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = root / "vault"
            applied = vault / "medical" / "MRI"
            same = root / "import" / "MRI"
            changed = root / "other" / "MRI"
            for folder, slice_text in ((applied, "slice"), (same, "slice"), (changed, "edited")):
                (folder / "A").mkdir(parents=True)
                (folder / "DICOMDIR").write_text("index")
                (folder / "A" / "Z01").write_text(slice_text)
            (applied / ".DS_Store").write_text("finder")
            conn = db.connect(root / "index.db")
            self.addCleanup(conn.close)
            ids = {}
            for key, source, status, target in (
                ("applied", root / "old" / "MRI", "applied", "medical"),
                ("same", same, "planned", "04_MEDICAL"),
                ("changed", changed, "planned", "04_MEDICAL"),
            ):
                ids[key] = db.upsert_file_record(conn, db.FileRecord(
                    source_id="test", source_path=str(source), file_name="MRI", ext="",
                    size_bytes=1, sha256=None, status=status,
                    target_rel_path=target, target_file_name="MRI",
                ))

            marked = dedup.mark_duplicate_folders(conn, vault)

            statuses = {record.id: record.status for record in db.iter_all(conn)}
            self.assertEqual(marked, 1)
            self.assertEqual(statuses[ids["same"]], "duplicate")
            self.assertEqual(statuses[ids["changed"]], "planned")


class ContentReviewReportTests(unittest.TestCase):
    """Tests for the private vault-wide opaque-name queue."""

    def test_refresh_and_plan_write_private_index_only_report(self) -> None:
        """Generic applied and planned files are listed without sending content to an LLM."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            conn = db.connect(root / "test.db")
            self.addCleanup(conn.close)
            specs = (
                ("Заява2.pdf", "applied", None, False, "never_send_to_llm"),
                ("шаблон2.docx", "applied", "pair", False, "normal"),
                ("Заява.pdf.asice", "applied", "signed", True, "never_send_to_llm"),
                ("Military_Application.pdf", "applied", None, False, "normal"),
                ("IMG_1234.jpg", "planned", None, False, "normal"),
                ("File009.jpg", "duplicate", None, False, "normal"),
            )
            for name, status, bundle_id, signed, flag in specs:
                db.upsert_file_record(conn, db.FileRecord(
                    source_id="test", source_path=str(root / "source" / name), file_name=name,
                    ext=Path(name).suffix, size_bytes=1, sha256=name, status=status,
                    target_rel_path="identity", target_file_name=name,
                    bundle_id=bundle_id, is_signed_immutable=signed, security_flag=flag,
                ))
            with patch.object(common, "get_repo_root", return_value=root):
                plan.refresh_reports(conn)
            path = root / "reports" / "plan" / "needs_content_review.csv"
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 4)
            self.assertEqual({row["review_kind"] for row in rows}, {"content_review", "bundle", "signed_immutable"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(str(root / "source"), path.read_text())
            llm_path = path.with_name("needs_llm.json")
            self.assertEqual(llm_path.stat().st_mode & 0o777, 0o600)
            llm = json.loads(llm_path.read_text())
            self.assertFalse(any(item["file_name"] == "Заява2.pdf" for item in llm))
            llm_path.chmod(0o644)
            _build_plan_in_test_root(conn, {}, {"categories": []}, _empty_media_filter(), root)
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(llm_path.stat().st_mode & 0o777, 0o600)

    def test_plan_and_refresh_refuse_symlinked_needs_llm_report_paths(self) -> None:
        """Unsafe queue destinations are rejected before neighboring reports are written."""
        for directory_link in (True, False):
            with self.subTest(directory_link=directory_link), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                conn = db.connect(root / "test.db")
                self.addCleanup(conn.close)
                outside = root / "outside"
                outside.mkdir()
                original = outside / "needs_llm.json"
                original.write_text("[]")
                reports_dir = root / "reports" / "plan"
                if directory_link:
                    reports_dir.parent.mkdir()
                    reports_dir.symlink_to(outside, target_is_directory=True)
                else:
                    reports_dir.mkdir(parents=True)
                    (reports_dir / original.name).symlink_to(original)
                with patch.object(common, "get_repo_root", return_value=root):
                    with self.assertRaises(OSError):
                        plan.refresh_reports(conn)
                    with self.assertRaises(OSError):
                        plan.build_plan(conn, {}, {"categories": []}, _empty_media_filter())
                self.assertFalse((reports_dir / "migration_plan.csv").exists())
                self.assertEqual(list(outside.iterdir()), [original])
                self.assertEqual(original.read_text(), "[]")

    def test_report_refuses_to_follow_a_symlink(self) -> None:
        """Generating the private queue must not overwrite a symlink target."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target.txt"
            target.write_text("unchanged")
            link = root / "report.csv"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                plan._write_content_review_csv([], link)
            self.assertEqual(target.read_text(), "unchanged")

    def test_private_json_writers_refuse_symlinked_parent_directories(self) -> None:
        """Private JSON writes do not follow a symlinked report directory."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "outside"
            outside.mkdir()
            existing = outside / "report.json"
            existing.write_text("unchanged")
            link = root / "reports"
            link.symlink_to(outside, target_is_directory=True)

            with self.assertRaises(OSError):
                fs_safe.write_new_private_json(link / "new.json", {"private": True})
            with self.assertRaises(OSError):
                fs_safe.write_private_json_atomic(link / "report.json", {"private": True})

            self.assertFalse((outside / "new.json").exists())
            self.assertEqual(existing.read_text(), "unchanged")

    def test_private_file_check_refuses_symlinked_parent(self) -> None:
        """An otherwise valid private file cannot be accepted through a directory symlink."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "real" / "nested" / "report.json"
            fs_safe.write_new_private_json(report, {"review": True})
            fs_safe.require_private_file(report)
            (root / "linked").symlink_to(root / "real", target_is_directory=True)
            with self.assertRaises(fs_safe.UnsafePathError):
                fs_safe.require_private_file(root / "linked" / "nested" / report.name)

    def test_report_does_not_truncate_a_hard_link_target(self) -> None:
        """Replacing the generated report does not modify another linked file."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target.txt"
            target.write_text("unchanged")
            report = root / "report.csv"
            os.link(target, report)
            plan._write_content_review_csv([], report)
            self.assertEqual(target.read_text(), "unchanged")
            self.assertEqual(report.read_text(), "id,status,vault_path,review_kind\n")


class ApplyDestinationCollisionTests(unittest.TestCase):
    """Tests for `apply._resolve_destination`'s same-name collision handling."""

    def _row(self, record_id: int, source_id: str, file_name: str) -> db.FileRecord:
        return db.FileRecord(
            id=record_id,
            source_id=source_id,
            source_path=f"/Users/example/{source_id}/{file_name}",
            file_name=file_name,
            ext=Path(file_name).suffix.lstrip("."),
            size_bytes=1,
            target_rel_path="03_PROPERTY_AND_AUTO/01_Kharkov_Duet/01_Ownership_and_Docs",
            target_file_name=file_name,
        )

    def test_two_different_sources_disambiguate_by_source_id(self) -> None:
        vault_root = Path("/MyVault")
        claimed: dict[Path, int] = {}
        notes: list[str] = []

        first = apply._resolve_destination(self._row(1, "work_mac", "1.jpg"), vault_root, claimed, notes)
        second = apply._resolve_destination(self._row(2, "personal_mac", "1.jpg"), vault_root, claimed, notes)

        self.assertEqual(first.name, "1.jpg")
        self.assertEqual(second.name, "1__personal_mac.jpg")

    def test_three_same_source_collisions_each_get_a_distinct_destination(self) -> None:
        """Regression test: a 3rd+ same-source collision must not silently overwrite the 2nd."""
        vault_root = Path("/MyVault")
        claimed: dict[Path, int] = {}
        notes: list[str] = []

        destinations = [
            apply._resolve_destination(self._row(i, "work_mac", "1.jpg"), vault_root, claimed, notes)
            for i in (1, 2, 3)
        ]

        self.assertEqual(len({str(dest) for dest in destinations}), 3)
        self.assertEqual([dest.name for dest in destinations], ["1.jpg", "1__work_mac.jpg", "1__work_mac_2.jpg"])

    def test_signed_immutable_collision_is_left_unresolved_instead_of_renamed(self) -> None:
        vault_root = Path("/MyVault")
        claimed: dict[Path, int] = {}
        notes: list[str] = []
        bundle_row = self._row(2, "work_mac", "1.jpg")
        bundle_row.is_signed_immutable = True

        apply._resolve_destination(self._row(1, "work_mac", "1.jpg"), vault_root, claimed, notes)
        result = apply._resolve_destination(bundle_row, vault_root, claimed, notes)

        self.assertIsNone(result)
        self.assertTrue(any("signed, immutable bundle" in note for note in notes))

    def test_apply_refuses_symlinked_parents_before_copying(self) -> None:
        """Neither ordinary files nor directory bundles can write through a vault link."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            vault = root / "vault"
            vault.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (vault / "category").symlink_to(outside, target_is_directory=True)
            file = root / "scan.pdf"
            file.write_bytes(b"test")
            folder = root / "bundle"
            folder.mkdir()
            (folder / "member.pdf").write_bytes(b"test")
            conn = db.connect(root / "test.db")
            self.addCleanup(conn.close)
            for source in (file, folder):
                db.upsert_file_record(conn, db.FileRecord(
                    source_id="test", source_path=str(source), file_name=source.name, ext=source.suffix,
                    size_bytes=4, sha256=source.name, status="planned",
                    target_rel_path="category/nested", target_file_name=source.name,
                ))
            for execute in (False, True):
                with self.subTest(execute=execute):
                    stats = apply.apply_plan(conn, {"vault_root": str(vault)}, mode="copy", execute=execute)
                    self.assertEqual(stats.applied, 0)
                    self.assertEqual(len(stats.errors), 2)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertEqual(len(list(db.iter_all(conn, status="planned"))), 2)


class FileNamingTests(unittest.TestCase):
    """Tests for `scripts.core.naming.compute_target_file_name`."""

    def test_date_in_file_name_wins_over_created_at_orig(self) -> None:
        name = naming.compute_target_file_name("2021-01-02_old_statement.pdf", "2023-04-15T10:00:00")
        self.assertEqual(name, "2021-01-02_old_statement.pdf")

    def test_every_supported_date_format_is_recognized_and_removed(self) -> None:
        cases = {
            "2021_01_02_old.pdf": "2021-01-02_old.pdf",
            "2021.01.02_old.pdf": "2021-01-02_old.pdf",
            "20210102_old.pdf": "2021-01-02_old.pdf",
            "02.01.2021_old.pdf": "2021-01-02_old.pdf",
            "02_01_2021_old.pdf": "2021-01-02_old.pdf",
            "old02012021.pdf": "2021-01-02_old.pdf",
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                self.assertEqual(naming.compute_target_file_name(original, None), expected)

    def test_day_first_date_beats_an_unrelated_recorded_timestamp(self) -> None:
        # The real archive had 42 of these: a document dated in its own name,
        # overridden by an mtime from whenever the file was last touched.
        name = naming.compute_target_file_name("BgExit25042026.pdf", "2026-09-11T08:00:00")
        self.assertEqual(name, "2026-04-25_BgExit.pdf")

    def test_non_date_digit_run_falls_back_to_created_at_orig(self) -> None:
        name = naming.compute_target_file_name("File0012.jpg", "2015-09-12T00:00:00")
        self.assertEqual(name, "2015-09-12_File0012.jpg")

    def test_opaque_names_are_flagged_without_marking_descriptive_names(self) -> None:
        """Only generic names should enter the local content-review queue."""
        opaque = (
            "2022-05-03_заява2.docx", "2022-04-24_Шаблон.docx", "IMG_9654.heic",
            "Untitled_00000000000000_001.jpg", "12336.pdf", "Document_Scan_01.pdf",
            "Dovidka_1234.pdf", "2022-05-03_заява2_signed.pdf", "Заява.pdf.asice",
        )
        meaningful = (
            "2022-05-03_Military_Office_Application_Template.pdf",
            "2013-05-14_Birth_Certificate_Scan_01.jpg",
            "2015-09-20_Theft_Case_Document_Scan_01.jpg",
            "scan_of_contract.pdf",
        )
        for name in opaque:
            with self.subTest(name=name):
                self.assertTrue(naming.needs_content_review(name))
        for name in meaningful:
            with self.subTest(name=name):
                self.assertFalse(naming.needs_content_review(name))

    def test_implausibly_old_recorded_date_is_rejected_rather_than_used(self) -> None:
        name = naming.compute_target_file_name("Answer.pdf", "1979-11-30T07:33:02")
        self.assertEqual(name, "Answer.pdf")

    def test_no_date_anywhere_yields_a_bare_description(self) -> None:
        self.assertEqual(naming.compute_target_file_name("2.jpg", None), "2.jpg")

    def test_category_is_not_embedded_in_the_name(self) -> None:
        name = naming.compute_target_file_name("doc.pdf", "2023-04-15T10:00:00")
        self.assertEqual(name, "2023-04-15_doc.pdf")

    def test_long_name_is_shortened_from_the_middle_keeping_its_tail(self) -> None:
        name = naming.compute_target_file_name(f"Protocol_{'x' * 90}_Validation_Report.pdf", None)
        self.assertLessEqual(len(name), naming.NAME_MAX_CHARS)
        self.assertLessEqual(len(name.encode("utf-8")), naming.NAME_MAX_BYTES)
        self.assertTrue(name.startswith("Protocol_"))
        self.assertTrue(name.endswith("_Validation_Report.pdf"))

    def test_cyrillic_name_respects_the_byte_budget_not_just_the_char_budget(self) -> None:
        name = naming.compute_target_file_name(f"Додаток_до_протоколу_{'я' * 90}_підпис.pdf", None)
        self.assertLessEqual(len(name.encode("utf-8")), naming.NAME_MAX_BYTES)
        self.assertTrue(name.endswith("_підпис.pdf"))

    def test_description_is_sanitized(self) -> None:
        name = naming.compute_target_file_name("a file (with) weird?? chars #2.pdf", None)
        self.assertEqual(name, "a_file_with_weird_chars_2.pdf")

    def test_stem_with_only_unsafe_characters_yields_file_placeholder(self) -> None:
        self.assertEqual(naming.compute_target_file_name("???.pdf", None), "file.pdf")

    def test_stem_that_is_only_a_date_keeps_just_the_date(self) -> None:
        self.assertEqual(naming.compute_target_file_name("2021-01-02.pdf", None), "2021-01-02.pdf")


class BundleSuffixDetectionTests(unittest.TestCase):
    """Tests that `bundle.detect_bundles` sees a signature in a compound extension."""

    def test_compound_container_is_detected_as_signed_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            compound = root / "Complaint.pdf.asice.zip"
            exported = root / "Filing.docx.p7s.signs.pdf"
            ordinary = root / "notes.zip"
            for path in (compound, exported, ordinary):
                path.write_bytes(b"x")

            found = bundle.detect_bundles([compound, exported, ordinary])

        self.assertTrue(found[compound].is_signed_immutable)
        self.assertTrue(found[exported].is_signed_immutable)
        self.assertNotIn(ordinary, found)

    def test_detached_signature_still_pairs_with_its_base_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            base = root / "ruling.html"
            signature = root / "ruling.html.p7s"
            for path in (base, signature):
                path.write_bytes(b"x")

            found = bundle.detect_bundles([base, signature])

        self.assertEqual(found[base].bundle_id, found[signature].bundle_id)
        self.assertEqual(sorted(p.name for p in found[base].members), ["ruling.html", "ruling.html.p7s"])

    def test_mid_name_signature_does_not_absorb_an_unrelated_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            exported = root / "Answer.p7s.pdf"
            sibling = root / "Answer.p7s"
            for path in (exported, sibling):
                path.write_bytes(b"x")

            found = bundle.detect_bundles([exported, sibling])

        self.assertNotEqual(found[exported].bundle_id, found[sibling].bundle_id)
        self.assertTrue(found[exported].is_signed_immutable)


class SignatureArtifactTests(unittest.TestCase):
    """Tests for `naming.is_signature_artifact`, the compound-extension guard."""

    def test_compound_signature_extensions_are_recognized(self) -> None:
        for file_name in (
            "ruling.html.p7s",
            "container.asice",
            "Complaint_Bank.pdf.asice.zip",
            "Filing_2021.docx.p7s.signs.pdf",
            "Answer.p7s.pdf",
        ):
            with self.subTest(file_name=file_name):
                self.assertTrue(naming.is_signature_artifact(file_name))

    def test_ordinary_names_are_not_treated_as_signed(self) -> None:
        for file_name in ("statement.pdf", "photo.jpg", "archive.zip", "notes.p7s.txt.bak"):
            with self.subTest(file_name=file_name):
                self.assertEqual(naming.is_signature_artifact(file_name), file_name.endswith(".bak"))


class DisambiguationTests(unittest.TestCase):
    """Tests for `naming.disambiguate` keeping one folder's names unique."""

    def test_free_name_is_returned_unchanged(self) -> None:
        self.assertEqual(naming.disambiguate("a.pdf", {"b.pdf"}, "/src/a.pdf"), "a.pdf")

    def test_taken_name_gains_a_deterministic_suffix(self) -> None:
        first = naming.disambiguate("a.pdf", {"a.pdf"}, "/src/one/a.pdf")
        again = naming.disambiguate("a.pdf", {"a.pdf"}, "/src/one/a.pdf")
        other = naming.disambiguate("a.pdf", {"a.pdf"}, "/src/two/a.pdf")

        self.assertNotEqual(first, "a.pdf")
        self.assertTrue(first.endswith(".pdf"))
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)

    def test_suffix_does_not_push_the_name_past_the_budget(self) -> None:
        long_name = naming.compute_target_file_name(f"{'я' * 90}_tail.pdf", None)
        unique = naming.disambiguate(long_name, {long_name}, "/src/x.pdf")
        self.assertLessEqual(len(unique.encode("utf-8")), naming.NAME_MAX_BYTES)
        self.assertNotEqual(unique, long_name)


class RenamingIntegrationTests(unittest.TestCase):
    """Tests for how `plan.classify_file` wires in `naming.compute_target_file_name`."""

    def test_rule_matched_document_gets_normalized_name(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "bank_docs",
                    "patterns": [r"/bank/"],
                    "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        outcome = plan.classify_file(
            "/Users/example/bank/statement.pdf",
            "statement.pdf",
            rules,
            media_filter,
            created_at_orig="2023-04-15T10:00:00",
        )

        self.assertEqual(outcome.target_file_name, "2023-04-15_statement.pdf")

    def test_compound_signature_extension_is_never_renamed_even_without_the_flag(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "bank_docs",
                    "patterns": [r"/bank/"],
                    "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }

        outcome = plan.classify_file(
            "/Users/example/bank/Complaint_0000.pdf.asice.zip",
            "Complaint_0000.pdf.asice.zip",
            rules,
            _empty_media_filter(),
            preserve_name=False,
            created_at_orig="2026-08-08T10:00:00",
        )

        self.assertEqual(outcome.target_file_name, "Complaint_0000.pdf.asice.zip")

    def test_signed_bundle_member_is_never_renamed(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "bank_docs",
                    "patterns": [r"/bank/"],
                    "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()

        outcome = plan.classify_file(
            "/Users/example/bank/ruling.html.p7s",
            "ruling.html.p7s",
            rules,
            media_filter,
            preserve_name=True,
            created_at_orig="2023-04-15T10:00:00",
        )

        self.assertEqual(outcome.target_file_name, "ruling.html.p7s")

    def test_needs_llm_and_excluded_media_branches_are_never_renamed(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["regular_media_extensions"] = [".jpg"]

        needs_llm = plan.classify_file(
            "/Users/example/Documents/42563.pdf", "42563.pdf", rules, media_filter, created_at_orig="2023-01-01T00:00:00"
        )
        excluded = plan.classify_file(
            "/Users/example/Downloads/IMG_1.jpg", "IMG_1.jpg", rules, media_filter, created_at_orig="2023-01-01T00:00:00"
        )

        self.assertEqual(needs_llm.target_file_name, "42563.pdf")
        self.assertEqual(excluded.target_file_name, "IMG_1.jpg")

    def test_unclassified_name_is_kept_but_shortened_to_the_budget(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        long_name = f"{'я' * 120}_tail.pdf"

        outcome = plan.classify_file(
            f"/Users/example/Documents/{long_name}", long_name, rules, _empty_media_filter()
        )

        self.assertEqual(outcome.classification_source, "needs_llm")
        self.assertLessEqual(len(outcome.target_file_name.encode("utf-8")), naming.NAME_MAX_BYTES)
        self.assertTrue(outcome.target_file_name.endswith("_tail.pdf"))


class BundleConsistencyRenamingTests(unittest.TestCase):
    """Tests for `plan._enforce_bundle_consistency` realigning a member's target folder."""

    def test_non_immutable_bundle_member_follows_its_canonical_members_target(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "bank_docs",
                    "patterns": [r"report\.docx$"],
                    "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
                    "media_class": "document",
                },
                {
                    "id": "legal_docs",
                    "patterns": [r"report\.pdf$"],
                    "target_rel_path": "01_IDENTITY_AND_PERSONAL/06_Legal_Case_Files",
                    "media_class": "document",
                },
            ],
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
                docx_id = db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="work_mac",
                        source_path="/Users/example/docs/report.docx",
                        file_name="report.docx",
                        ext="docx",
                        size_bytes=111,
                        sha256="d" * 64,
                        md5="e" * 32,
                        bundle_id="report-bundle",
                        is_signed_immutable=False,
                        created_at_orig="2023-04-15T10:00:00",
                    ),
                )
                pdf_id = db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="work_mac",
                        source_path="/Users/example/docs/report.pdf",
                        file_name="report.pdf",
                        ext="pdf",
                        size_bytes=222,
                        sha256="f" * 64,
                        md5="0" * 32,
                        bundle_id="report-bundle",
                        is_signed_immutable=False,
                        created_at_orig="2023-04-15T10:00:00",
                    ),
                )
                self.assertLess(docx_id, pdf_id)

                _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)

                pdf_final = next(r for r in db.iter_all(conn) if r.id == pdf_id)
            finally:
                conn.close()

        self.assertEqual(pdf_final.target_rel_path, "02_FINANCE_AND_TAX/01_Banks")
        self.assertEqual(pdf_final.target_file_name, "2023-04-15_report.pdf")


class UniqueTargetNameTests(unittest.TestCase):
    """Tests for `plan._enforce_unique_target_names` resolving collisions in the plan itself."""

    def test_two_documents_that_shorten_alike_get_distinct_planned_names(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "filings",
                    "patterns": [r"/filings/"],
                    "target_rel_path": "02_FINANCE_AND_TAX/03_Taxes_UA",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()
        shared = "Dodatok_do_protokolu_" + "z" * 70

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
                for index, suffix in enumerate(("_a.pdf", "_b.pdf", "_c.pdf")):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="work_mac",
                            source_path=f"/Users/example/filings/{shared}{suffix}",
                            file_name=f"{shared}{suffix}",
                            ext="pdf",
                            size_bytes=100 + index,
                            sha256=str(index) * 64,
                            md5=str(index) * 32,
                            created_at_orig="2023-04-15T10:00:00",
                        ),
                    )

                _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)
                planned = [r for r in db.iter_all(conn) if r.status == "planned"]
            finally:
                conn.close()

        self.assertEqual(len(planned), 3)
        names = {record.target_file_name for record in planned}
        self.assertEqual(len(names), 3)
        for name in names:
            self.assertLessEqual(len(name), naming.NAME_MAX_CHARS)


class PlanInvariantTests(unittest.TestCase):
    """Tests for `plan._assert_plan_invariants` refusing to emit a broken plan."""

    def _record(self, **overrides: object) -> db.FileRecord:
        defaults = {
            "source_id": "work_mac",
            "source_path": "/Users/example/docs/a.pdf",
            "file_name": "a.pdf",
            "ext": "pdf",
            "size_bytes": 10,
            "target_rel_path": "02_FINANCE_AND_TAX/03_Taxes_UA",
            "target_file_name": "2023-01-01_a.pdf",
            "status": "planned",
            "id": 1,
        }
        return db.FileRecord(**{**defaults, **overrides})

    def test_a_consistent_plan_passes(self) -> None:
        records = [self._record(), self._record(id=2, target_file_name="2023-01-01_b.pdf")]
        plan._assert_plan_invariants(records, [".pdf"])

    def test_duplicate_destination_is_rejected(self) -> None:
        records = [self._record(), self._record(id=2, source_path="/Users/example/other/a.pdf")]
        with self.assertRaises(plan.PlanInvariantError):
            plan._assert_plan_invariants(records, [".pdf"])

    def test_two_signed_files_sharing_a_name_are_left_for_apply_to_report(self) -> None:
        records = [
            self._record(file_name="x.p7s", target_file_name="x.p7s", is_signed_immutable=True),
            self._record(
                id=2,
                source_path="/Users/example/other/x.p7s",
                file_name="x.p7s",
                target_file_name="x.p7s",
                is_signed_immutable=True,
            ),
        ]
        plan._assert_plan_invariants(records, [".pdf"])

    def test_renamed_signed_file_is_rejected(self) -> None:
        records = [self._record(file_name="x.pdf.asice.zip", target_file_name="2023-01-01_x_pdf_asice.zip")]
        with self.assertRaises(plan.PlanInvariantError):
            plan._assert_plan_invariants(records, [".pdf"])

    def test_document_dropped_as_bulk_media_is_rejected(self) -> None:
        records = [self._record(status="excluded_media", target_rel_path=None, media_class="regular_media")]
        with self.assertRaises(plan.PlanInvariantError):
            plan._assert_plan_invariants(records, [".pdf"])


class SystemJunkFilterTests(unittest.TestCase):
    """Tests for the `system_junk_filenames` / `system_junk` media-class contract."""

    def test_known_os_metadata_files_are_excluded_without_reaching_needs_llm(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["system_junk_filenames"] = [".DS_Store", "Thumbs.db"]

        ds_store = plan.classify_file("/Users/example/Documents/docs/.DS_Store", ".DS_Store", rules, media_filter)
        unrelated = plan.classify_file("/Users/example/Documents/notes.txt", "notes.txt", rules, media_filter)

        self.assertEqual(ds_store.media_class, "system_junk")
        self.assertIsNone(ds_store.target_rel_path)
        self.assertEqual(ds_store.classification_source, "excluded_media")
        self.assertEqual(unrelated.classification_source, "needs_llm")

    def test_system_junk_check_wins_even_inside_a_matching_rule_category_path(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "passports_ua",
                    "patterns": [r"passport"],
                    "target_rel_path": "01_IDENTITY_AND_PERSONAL/01_Passports_UA",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()
        media_filter["system_junk_filenames"] = [".DS_Store"]

        outcome = plan.classify_file("/Users/example/docs/passport/.DS_Store", ".DS_Store", rules, media_filter)

        self.assertEqual(outcome.media_class, "system_junk")
        self.assertEqual(outcome.classification_source, "excluded_media")

    def test_editor_bookkeeping_files_are_excluded_by_pattern(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "civil",
                    "patterns": [r"/docs/"],
                    "target_rel_path": "01_IDENTITY_AND_PERSONAL/03_Civil_Registry",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = _empty_media_filter()
        media_filter["system_junk_filename_patterns"] = [r"^~\$", r"^Backup of ", r"^\.picasa"]

        for file_name in ("~$Template.docx", "Backup of Template.docx", ".picasa.ini"):
            with self.subTest(file_name=file_name):
                outcome = plan.classify_file(f"/Users/example/docs/{file_name}", file_name, rules, media_filter)
                self.assertEqual(outcome.media_class, "system_junk")
                self.assertIsNone(outcome.target_rel_path)

    def test_configured_appledouble_filter_excludes_only_the_sidecar(self) -> None:
        rules = {
            "categories": [
                {
                    "id": "bank",
                    "patterns": [r"/bank/"],
                    "target_rel_path": "02_FINANCE/01_Bank",
                    "media_class": "document",
                },
            ],
            "never_send_to_llm": [],
            "never_sync_to_onedrive": [],
        }
        media_filter = common.load_media_filter()
        directory = "/Volumes/Example Disk/Users/example/Documents/bank/"

        sidecar = plan.classify_file(directory + "._statement.pdf", "._statement.pdf", rules, media_filter)
        document = plan.classify_file(directory + "statement.pdf", "statement.pdf", rules, media_filter)

        self.assertEqual(sidecar.media_class, "system_junk")
        self.assertEqual(sidecar.classification_source, "excluded_media")
        self.assertIsNone(sidecar.target_rel_path)
        self.assertEqual(document.classification_source, "rule")

    def test_local_keep_path_patterns_keep_only_matching_media(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        config = {"media_filter_local": {"keep_path_patterns": [r"^/Volumes/Example Disk/Documents/trade/"]}}
        media_filter = common.load_media_filter(config=config)

        kept = plan.classify_file("/Volumes/Example Disk/Documents/trade/IMG_1.jpg", "IMG_1.jpg", rules, media_filter)
        other = plan.classify_file("/Volumes/Example Disk/Documents/misc/IMG_2.jpg", "IMG_2.jpg", rules, media_filter)

        self.assertEqual(kept.classification_source, "needs_llm")
        self.assertEqual(other.classification_source, "excluded_media")
        with self.assertRaises(common.VaultConfigError):
            common.load_media_filter(config={"media_filter_local": {"keep_path_patterns": "trade"}})

    def test_unpacked_software_tree_is_excluded_by_path(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["system_junk_path_patterns"] = [r"/mbadolato-iTerm2-Color-Schemes"]

        outcome = plan.classify_file(
            "/Users/example/Downloads/mbadolato-iTerm2-Color-Schemes-64184d9/README.md",
            "README.md",
            rules,
            media_filter,
        )

        self.assertEqual(outcome.media_class, "system_junk")
        self.assertEqual(outcome.classification_source, "excluded_media")


class DocumentExtensionGuardTests(unittest.TestCase):
    """Tests that a document is never dropped as bulk media by a path rule."""

    def test_pdf_in_a_regular_media_source_dir_is_kept_for_classification(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["regular_media_source_dirs"] = ["Downloads"]
        media_filter["document_extensions"] = [".pdf"]

        kept = plan.classify_file("/Users/example/Downloads/bank_transfer_01.pdf", "bank_transfer_01.pdf", rules, media_filter)

        self.assertEqual(kept.classification_source, "needs_llm")
        self.assertNotEqual(kept.media_class, "regular_media")

    def test_photo_in_the_same_dir_is_still_excluded(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["regular_media_source_dirs"] = ["Downloads"]
        media_filter["document_extensions"] = [".pdf"]

        excluded = plan.classify_file("/Users/example/Downloads/holiday.jpg", "holiday.jpg", rules, media_filter)

        self.assertEqual(excluded.media_class, "regular_media")
        self.assertIsNone(excluded.target_rel_path)

    def test_junk_path_still_wins_over_the_document_guard(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["document_extensions"] = [".md"]
        media_filter["system_junk_path_patterns"] = [r"/mbadolato-iTerm2-Color-Schemes"]

        outcome = plan.classify_file(
            "/Users/example/Downloads/mbadolato-iTerm2-Color-Schemes-64184d9/README.md",
            "README.md",
            rules,
            media_filter,
        )

        self.assertEqual(outcome.media_class, "system_junk")

    def test_kept_copy_wins_over_an_earlier_excluded_copy_of_the_same_content(self) -> None:
        rules = {"categories": [], "never_send_to_llm": [], "never_sync_to_onedrive": []}
        media_filter = _empty_media_filter()
        media_filter["regular_media_source_dirs"] = ["Downloads"]

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            conn = db.connect(tmp_root / "test_vault.db")
            try:
                for source_path, created_at, status in (
                    ("/Users/example/Downloads/report.html", "2026-01-01T10:00:00", "excluded_media"),
                    ("/Users/example/MyVault/00_INBOX/report.html", "2026-01-02T10:00:00", "duplicate"),
                ):
                    db.upsert_file_record(
                        conn,
                        db.FileRecord(
                            source_id="inbox",
                            source_path=source_path,
                            file_name="report.html",
                            ext="html",
                            size_bytes=100,
                            sha256="a" * 64,
                            md5="a" * 32,
                            created_at_orig=created_at,
                            status=status,
                        ),
                    )

                _build_plan_in_test_root(conn, {}, rules, media_filter, tmp_root)
                statuses = {Path(r.source_path).parent.name: r.status for r in db.iter_all(conn)}
            finally:
                conn.close()

        self.assertEqual(statuses, {"Downloads": "duplicate", "00_INBOX": "planned"})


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

                result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)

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
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)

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
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)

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
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)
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
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)
            finally:
                conn.close()

        mock_classify.assert_not_called()
        self.assertEqual(result.dial_classified, 0)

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
                with patch("scripts.core.ai_provider.common.read_keychain_secret", return_value="fake-api-key"):
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)
            finally:
                conn.close()

        self.assertEqual(result.dial_classified, 0)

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
                with patch("scripts.core.ai_provider.common.read_keychain_secret", return_value=None) as mock_read:
                    result = _build_plan_in_test_root(conn, config, rules, media_filter, tmp_root)
            finally:
                conn.close()

        mock_read.assert_called_once_with(plan.dial_api._DEFAULT_KEYCHAIN_SERVICE)
        self.assertEqual(result.dial_classified, 0)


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
