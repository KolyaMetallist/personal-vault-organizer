"""Regression tests for SQLite transaction ownership and rollback."""

from __future__ import annotations

import sqlite3
import unittest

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


if __name__ == "__main__":
    unittest.main()
