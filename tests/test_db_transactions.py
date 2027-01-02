"""Regression tests for SQLite transaction ownership and rollback."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.core.infra import db


class DatabaseTransactionTests(unittest.TestCase):
    """Verify repository helpers respect the active transaction owner."""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, status TEXT)")
        self.conn.execute("INSERT INTO files VALUES (1, 'scanned')")
        self.conn.commit()
        self.addCleanup(self.conn.close)

    def test_update_fields_does_not_commit_a_caller_transaction(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with db.transaction(self.conn):
                db.update_fields(self.conn, 1, status="applied")
                raise RuntimeError("abort")

        status = self.conn.execute("SELECT status FROM files WHERE id = 1").fetchone()[0]
        self.assertEqual(status, "scanned")

    def test_commit_failure_rolls_back_and_closes_transaction(self) -> None:
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(
            "CREATE TABLE parents (id INTEGER PRIMARY KEY);"
            "CREATE TABLE children (parent_id INTEGER REFERENCES parents(id) DEFERRABLE INITIALLY DEFERRED);"
        )

        with self.assertRaises(sqlite3.IntegrityError):
            with db.transaction(self.conn):
                self.conn.execute("INSERT INTO children VALUES (99)")

        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM children").fetchone()[0], 0)

    def test_update_fields_commits_when_no_caller_transaction_exists(self) -> None:
        db.update_fields(self.conn, 1, status="applied")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT status FROM files WHERE id = 1").fetchone()[0], "applied")


class DatabaseConnectSafetyTests(unittest.TestCase):
    """Verify `db.connect()` refuses symlinked parents, databases, and SQLite sidecars."""

    def test_connect_refuses_symlinked_parents_and_existing_links(self) -> None:
        """Missing or existing parent symlinks and linked DB/WAL files fail before SQLite opens."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir).resolve()
            vault = root / "vault"
            vault.mkdir()
            outside = root / "outside"
            outside.mkdir()
            linked_meta = vault / "_META"
            linked_meta.symlink_to(outside, target_is_directory=True)

            with self.assertRaises(OSError):
                db.connect(linked_meta / "vault.db")
            with self.assertRaises(OSError):
                db.connect(linked_meta / "nested" / "vault.db")
            self.assertEqual(list(outside.iterdir()), [])

            real_meta = vault / "real_meta"
            real_meta.mkdir()
            linked_db = real_meta / "vault.db"
            linked_db.symlink_to(outside / "vault.db")
            with self.assertRaises(OSError):
                db.connect(linked_db)
            self.assertFalse((outside / "vault.db").exists())

            sidecar_db = real_meta / "sidecar.db"
            linked_wal = real_meta / "sidecar.db-wal"
            linked_wal.symlink_to(outside / "sidecar.db-wal")
            with self.assertRaises(OSError):
                db.connect(sidecar_db)
            self.assertFalse(sidecar_db.exists())
            self.assertFalse((outside / "sidecar.db-wal").exists())

            valid_db = vault / "nested" / "meta" / "vault.db"
            conn = db.connect(valid_db)
            try:
                self.assertTrue(valid_db.is_file())
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
