"""Unit tests for the provider-agnostic AI client (`scripts.core.ai_provider`)."""

from __future__ import annotations

import json
import os
import unittest
import urllib.error
from unittest import mock

from scripts.core import ai_provider, cli, common
from scripts.core.infra.ai import dial_api


class AIProviderTests(unittest.TestCase):
    """Verify DIAL and OpenAI-compatible provider resolution and request building."""

    def test_load_legacy_dial_config(self) -> None:
        """Legacy `dial_api` block resolves to provider=`dial`."""
        cfg = {
            "dial_api": {
                "enabled": True,
                "base_url": "https://dial.example.com/",
                "model": "test-model",
                "keychain_service": "MY_DIAL_KEY",
            }
        }
        parsed = ai_provider.load_provider_config(cfg)
        self.assertEqual(parsed.provider, "dial")
        self.assertTrue(parsed.enabled)
        self.assertEqual(parsed.base_url, "https://dial.example.com")
        self.assertEqual(parsed.model, "test-model")
        self.assertEqual(parsed.keychain_service, "MY_DIAL_KEY")

    def test_load_generic_ai_api_config_takes_precedence(self) -> None:
        """`ai_api` overrides `dial_api` and supports OpenAI-compatible endpoints."""
        cfg = {
            "dial_api": {"enabled": False, "base_url": "https://old.example.com", "model": "old"},
            "ai_api": {
                "provider": "openai_compatible",
                "enabled": True,
                "base_url": "https://api.example.com/",
                "model": "gpt-test",
                "api_key_env": "TEST_AI_KEY",
            },
        }
        parsed = ai_provider.load_provider_config(cfg)
        self.assertEqual(parsed.provider, "openai_compatible")
        self.assertTrue(parsed.enabled)
        self.assertEqual(parsed.base_url, "https://api.example.com")
        self.assertEqual(parsed.api_key_env, "TEST_AI_KEY")
        self.assertIsNone(parsed.api_version)

    def test_openai_compatible_endpoint_uses_bearer_and_v1_path(self) -> None:
        """OpenAI-compatible providers use `/v1/chat/completions` and `Authorization: Bearer`."""
        settings = ai_provider.ProviderConfig(
            provider="openai_compatible",
            enabled=True,
            base_url="https://api.example.com",
            model="gpt-test",
            api_key_env="TEST_AI_KEY",
        )
        provider = ai_provider.OpenAICompatibleProvider(settings)
        with mock.patch.dict(os.environ, {"TEST_AI_KEY": "dummy-token"}, clear=False):
            url, headers = provider._endpoint_and_headers()
        self.assertEqual(url, "https://api.example.com/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer dummy-token")

    def test_chat_completion_uses_no_redirect_opener(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'
        opener = mock.Mock()
        opener.open.return_value = response
        settings = ai_provider.ProviderConfig(
            provider="openai_compatible",
            enabled=True,
            base_url="https://api.example.com",
            model="gpt-test",
        )
        with mock.patch.object(ai_provider.urllib.request, "build_opener", return_value=opener) as build_opener:
            result = ai_provider.OpenAICompatibleProvider(settings).chat_completion([], retry_delays=())
        self.assertEqual(result, "ok")
        self.assertIsInstance(build_opener.call_args.args[0], ai_provider.NoRedirectHandler)
        opener.open.assert_called_once()

    def test_redirect_is_not_followed_for_chat_completion(self) -> None:
        settings = ai_provider.ProviderConfig(
            provider="openai_compatible",
            enabled=True,
            base_url="https://api.example.com",
            model="gpt-test",
        )
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://api.example.com/v1/chat/completions", 302, "redirect", {}, None
        )
        with (
            mock.patch.object(ai_provider.urllib.request, "build_opener", return_value=opener),
            self.assertRaises(ai_provider.AIProviderError),
        ):
            ai_provider.OpenAICompatibleProvider(settings).chat_completion([], retry_delays=())
        opener.open.assert_called_once()

    def test_dial_endpoint_requires_keychain_secret(self) -> None:
        """DIAL raises an error without exposing secrets when no Keychain entry exists."""
        settings = ai_provider.ProviderConfig(
            provider="dial",
            enabled=True,
            base_url="https://dial.example.com",
            model="dial-model",
            keychain_service="MISSING_KEY",
        )
        provider = ai_provider.OpenAICompatibleProvider(settings)
        with (
            mock.patch.object(common, "read_keychain_secret", return_value=None),
            self.assertRaises(ai_provider.AIProviderError),
        ):
            provider._endpoint_and_headers()

    def test_cli_ai_flags_override_active_provider_and_preserve_legacy_aliases(self) -> None:
        """All AI flags override the selected provider without mutating config."""
        parser = cli._build_parser()
        for config in (
            {"dial_api": {"enabled": True}},
            {"dial_api": {"enabled": True}, "ai_api": {"provider": "openai_compatible", "enabled": True}},
            {"dial_api": {"enabled": True}, "ai_api": {"provider": "dial", "enabled": False}},
        ):
            original_enabled = ai_provider.is_enabled(config)
            for command in ("plan", "intake", "content-review"):
                base = [command] + (["--report", "review.json"] if command == "content-review" else [])
                for flag, expected in (("--ai", True), ("--no-ai", False), ("--dial", True), ("--no-dial", False)):
                    with self.subTest(config=config, command=command, flag=flag):
                        args = parser.parse_args([*base, flag])
                        effective = cli._config_with_dial_override(config, args.dial)
                        self.assertEqual(ai_provider.is_enabled(effective), expected)
                        self.assertEqual(ai_provider.is_enabled(config), original_enabled)
                args = parser.parse_args(base)
                self.assertIsNone(args.dial)
                self.assertIs(cli._config_with_dial_override(config, args.dial), config)

    def test_retry_ai_and_legacy_retry_dial_are_aliases(self) -> None:
        parser = cli._build_parser()
        for flag in ("--retry-ai", "--retry-dial"):
            with self.subTest(flag=flag):
                args = parser.parse_args(["content-review", "--report", "review.json", flag])
                self.assertTrue(args.retry_dial)


if __name__ == "__main__":
    unittest.main()


class DialBatchResponseTests(unittest.TestCase):
    """Verify batch suggestions only map back to the requested index records."""

    def test_only_unique_requested_integer_ids_are_kept(self) -> None:
        def suggestion(item_id: object, target: str) -> dict:
            return {
                "id": item_id,
                "suggested_target_rel_path": target,
                "suggested_category": "c",
                "confidence": 0.5,
                "rationale": "r",
            }

        items = [
            {"id": 1, "source_path": "/a", "file_name": "a"},
            {"id": 2, "source_path": "/b", "file_name": "b"},
            {"id": 3, "source_path": "/c", "file_name": "c"},
        ]
        response = [
            suggestion(True, "bool"),
            suggestion("2", "string"),
            suggestion(2, "first"),
            suggestion(2, "second"),
            suggestion(3, "ok"),
            suggestion(99, "unknown"),
        ]
        provider = mock.Mock()
        provider.chat_completion.return_value = json.dumps(response)
        with mock.patch.object(dial_api.ai_provider, "resolve_provider", return_value=provider):
            result = dial_api.classify_needs_llm_batch(items, {})
        self.assertEqual([(r["id"], r["suggested_target_rel_path"]) for r in result], [(3, "ok")])
