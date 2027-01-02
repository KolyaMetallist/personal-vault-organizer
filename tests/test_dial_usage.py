"""Tests for private DIAL limits snapshots."""

from __future__ import annotations

import contextlib
import io
import json
import stat
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from scripts.core import cli, common, dial_usage


class DialUsageTests(unittest.TestCase):
    """Exercise configured-model reporting without live credentials or network calls."""

    def setUp(self) -> None:
        """Create a synthetic configuration and isolated output directory."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.report = Path(self.tmp.name) / "snapshot.json"
        self.config = {
            "vault_root": "~/MyVault",
            "dial_api": {
                "enabled": False,
                "base_url": "https://dial.example.com",
                "model": "model/variant",
                "keychain_service": "TEST_SERVICE",
            }
        }

    def test_snapshot_uses_configured_model_and_records_partial_errors(self) -> None:
        """Model usage is recorded even if the global endpoints are unavailable."""
        responses = [
            {"status": 404, "error": "HTTP 404"},
            {"status": 403, "error": "HTTP 403"},
            {"status": 200, "data": {"dayTokenStats": {"total": 100, "used": 25}}},
        ]
        with (
            mock.patch.object(common, "read_keychain_secret", return_value="dummy-secret") as keychain,
            mock.patch.object(dial_usage, "_fetch", side_effect=responses) as fetch,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(dial_usage.create_snapshot(self.config, self.report))
        keychain.assert_called_once_with("TEST_SERVICE")
        self.assertEqual(
            fetch.call_args_list[2].args[0], "https://dial.example.com/v1/deployments/model%2Fvariant/limits"
        )
        snapshot = json.loads(self.report.read_text())
        self.assertEqual(snapshot["model"], "model/variant")
        self.assertEqual(
            snapshot["endpoints"]["/v1/deployments/model%2Fvariant/limits"]["data"]["dayTokenStats"]["used"], 25
        )
        self.assertEqual(snapshot["endpoints"]["/v1/user/limits"]["status"], 404)
        self.assertNotIn("dummy-secret", self.report.read_text())
        self.assertEqual(stat.S_IMODE(self.report.stat().st_mode), 0o600)

    def test_model_failure_returns_failure_and_preserves_existing_report(self) -> None:
        """Failures remain visible and existing reports are never overwritten."""
        with (
            mock.patch.object(common, "read_keychain_secret", return_value="dummy-secret"),
            mock.patch.object(dial_usage, "_fetch", return_value={"status": 404, "error": "HTTP 404"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(dial_usage.create_snapshot(self.config, self.report))
            before = self.report.read_bytes()
            with self.assertRaises(dial_usage.DialUsageError):
                dial_usage.create_snapshot(self.config, self.report)
        self.assertEqual(self.report.read_bytes(), before)

    def test_fetch_redacts_echoed_key_and_does_not_follow_redirects(self) -> None:
        """Responses cannot write echoed credentials; redirects remain errors."""
        response = mock.MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = b'{"value":"dummy-secret"}'
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(dial_usage.urllib.request, "build_opener", return_value=opener) as builder:
            result = dial_usage._fetch("https://dial.example.com/v1/user/limits", "dummy-secret", 20)
        self.assertEqual(result["data"]["value"], "[REDACTED]")
        self.assertIsInstance(builder.call_args.args[0], dial_usage._NoRedirect)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Api-key"), "dummy-secret")
        self.assertIsNone(dial_usage._NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))
        opener.open.side_effect = urllib.error.HTTPError(request.full_url, 302, "redirect", {}, None)
        with mock.patch.object(dial_usage.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(dial_usage._fetch(request.full_url, "dummy-secret", 20)["status"], 302)

    def test_unrecognized_model_response_is_not_success(self) -> None:
        """A JSON error object returned with HTTP 200 is not a limits snapshot."""
        with (
            mock.patch.object(common, "read_keychain_secret", return_value="dummy-secret"),
            mock.patch.object(dial_usage, "_fetch", return_value={"status": 200, "data": {"error": "unavailable"}}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(dial_usage.create_snapshot(self.config, self.report))
        snapshot = json.loads(self.report.read_text())
        self.assertIn("recognizable", snapshot["endpoints"]["/v1/deployments/model%2Fvariant/limits"]["error"])

    def test_invalid_provider_url_and_missing_key_fail(self) -> None:
        """Reject unsafe endpoints and absent credentials before making requests."""
        self.config["dial_api"]["base_url"] = "http://dial.example.com"
        with mock.patch.object(dial_usage, "_fetch") as fetch, self.assertRaises(dial_usage.DialUsageError):
            dial_usage.create_snapshot(self.config, self.report)
        fetch.assert_not_called()
        self.config["dial_api"]["base_url"] = "https://dial.example.com"
        with (
            mock.patch.object(common, "read_keychain_secret", return_value=None),
            self.assertRaises(dial_usage.DialUsageError),
        ):
            dial_usage.create_snapshot(self.config, self.report)
        self.assertFalse(self.report.exists())

    def test_cli_does_not_open_database(self) -> None:
        """Usage snapshots work independently of the vault database."""
        with (
            mock.patch.object(common, "load_config", return_value=self.config),
            mock.patch.object(dial_usage, "create_snapshot", return_value=False) as create,
            mock.patch.object(cli.db, "connect") as connect,
        ):
            self.assertEqual(cli.main(["dial-usage", "--report", str(self.report)]), 1)
        create.assert_called_once()
        self.assertIsInstance(create.call_args.args[0], common.VaultConfig)
        self.assertEqual(create.call_args.args[0].dial_api, self.config["dial_api"])
        self.assertEqual(create.call_args.args[1], self.report)
        connect.assert_not_called()

    def test_cli_creates_default_reports_subdirectory(self) -> None:
        """Default snapshots go into a dedicated subdirectory, created on demand."""
        with (
            mock.patch.object(common, "load_config", return_value=self.config),
            mock.patch.object(common, "get_repo_root", return_value=Path(self.tmp.name)),
            mock.patch.object(dial_usage, "create_snapshot", return_value=True) as create,
        ):
            self.assertEqual(cli.main(["dial-usage"]), 0)
        report = create.call_args.args[1]
        self.assertEqual(report.parent, Path(self.tmp.name) / "reports" / "dial")
        self.assertTrue(report.parent.is_dir())
        self.assertTrue(report.name.startswith("dial_usage_"))

    def test_cli_refuses_symlinked_default_reports_directory(self) -> None:
        """A symlinked `reports/` directory must fail before creating `dial/` outside the repo."""
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        (repo / "reports").symlink_to(outside, target_is_directory=True)
        stderr = io.StringIO()
        with (
            mock.patch.object(common, "load_config", return_value=self.config),
            mock.patch.object(common, "get_repo_root", return_value=repo),
            mock.patch.object(dial_usage, "create_snapshot") as create,
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(cli.main(["dial-usage"]), 1)
        create.assert_not_called()
        self.assertFalse((outside / "dial").exists())
        self.assertIn("dial-usage:", stderr.getvalue())

    def test_cli_rejects_invalid_vault_config_before_dispatch(self) -> None:
        config = {**self.config, "sources": "not-a-list"}
        stderr = io.StringIO()
        with (
            mock.patch.object(common, "load_config", return_value=config),
            mock.patch.object(dial_usage, "create_snapshot") as create,
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(cli.main(["dial-usage"]), 1)
        create.assert_not_called()
        self.assertIn("Invalid config.local.yaml", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
