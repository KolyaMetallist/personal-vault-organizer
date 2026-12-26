"""Unit tests for the provider-agnostic AI client (`scripts.core.ai_provider`)."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from scripts.core import ai_provider, common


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


if __name__ == "__main__":
    unittest.main()
