"""Provider-agnostic AI chat-completions client (DIAL and any OpenAI-compatible API).

Supports:
- DIAL (`provider: dial` or legacy `dial_api:` config block, `Api-Key` header,
  `/openai/deployments/<model>/chat/completions?api-version=...`).
- Any OpenAI-compatible HTTP endpoint (`provider: openai_compatible`, `Authorization: Bearer`,
  `/v1/chat/completions`, e.g. OpenAI, OpenRouter, LiteLLM, vLLM, Ollama, Gemini OpenAI compat).

API keys are read only from the macOS Keychain (`keychain_service`) or an explicitly
named environment variable (`api_key_env`). Secrets are never hardcoded, logged, or printed.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Protocol

from scripts.core import common

_DEFAULT_DIAL_KEYCHAIN_SERVICE = "DIAL_API_KEY"
_DEFAULT_API_VERSION = "2024-02-01"
_DEFAULT_RETRY_DELAYS = (3, 8, 20, 45)


class AIProviderError(Exception):
    """Raised when an AI provider is misconfigured, unreachable, or returns invalid output."""


@dataclass(frozen=True)
class ProviderConfig:
    """Resolved settings for an external chat-completions provider.

    Attributes:
        provider: Either `dial` or `openai_compatible`.
        enabled: Whether external classification calls are allowed.
        base_url: Base endpoint URL without trailing slash.
        model: Deployment or model name.
        api_version: Optional Azure/DIAL query-string `api-version`.
        keychain_service: Optional macOS Keychain service name.
        api_key_env: Optional environment variable holding the API key.
        timeout_seconds: HTTP request timeout in seconds.
    """

    provider: str
    enabled: bool
    base_url: str
    model: str
    api_version: str | None = None
    keychain_service: str | None = None
    api_key_env: str | None = None
    timeout_seconds: int = 120


class AIProvider(Protocol):
    """Minimal contract satisfied by any chat-completions provider."""

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.0,
        retry_delays: tuple[int, ...] = _DEFAULT_RETRY_DELAYS,
    ) -> str:
        """Send chat messages and return the assistant text content."""


def load_provider_config(config: dict) -> ProviderConfig:
    """Build a `ProviderConfig` from `config["ai_api"]` or legacy `config["dial_api"]`.

    Args:
        config: Loaded vault configuration mapping.

    Returns:
        Normalized provider settings (`enabled=False` when absent or malformed).
    """
    raw = config.get("ai_api")
    if isinstance(raw, dict):
        provider = str(raw.get("provider") or "openai_compatible").strip().lower()
        keychain_default = _DEFAULT_DIAL_KEYCHAIN_SERVICE if provider == "dial" else None
        return ProviderConfig(
            provider=provider,
            enabled=bool(raw.get("enabled", False)),
            base_url=str(raw.get("base_url") or "").strip().rstrip("/"),
            model=str(raw.get("model") or "").strip(),
            api_version=str(raw.get("api_version") or (_DEFAULT_API_VERSION if provider == "dial" else "")).strip()
            or None,
            keychain_service=(raw.get("keychain_service") or keychain_default),
            api_key_env=(raw.get("api_key_env") or None),
            timeout_seconds=int(raw.get("timeout_seconds") or 120),
        )

    dial = config.get("dial_api")
    if isinstance(dial, dict):
        return ProviderConfig(
            provider="dial",
            enabled=bool(dial.get("enabled", False)),
            base_url=str(dial.get("base_url") or "").strip().rstrip("/"),
            model=str(dial.get("model") or "").strip(),
            api_version=str(dial.get("api_version") or _DEFAULT_API_VERSION).strip() or None,
            keychain_service=dial.get("keychain_service") or _DEFAULT_DIAL_KEYCHAIN_SERVICE,
            api_key_env=dial.get("api_key_env") or None,
            timeout_seconds=int(dial.get("timeout_seconds") or 120),
        )

    return ProviderConfig(provider="dial", enabled=False, base_url="", model="")


def is_enabled(config: dict) -> bool:
    """Return True when an AI provider is enabled in `config`."""
    return load_provider_config(config).enabled


def _read_api_key(settings: ProviderConfig) -> str | None:
    """Resolve an API key from Keychain or an explicitly named env var."""
    if settings.keychain_service:
        secret = common.read_keychain_secret(settings.keychain_service)
        if secret:
            return secret
    if settings.api_key_env:
        return os.environ.get(settings.api_key_env) or None
    return None


class OpenAICompatibleProvider:
    """HTTP client for DIAL and OpenAI-compatible chat-completions APIs."""

    def __init__(self, settings: ProviderConfig) -> None:
        """Create a provider client for `settings`."""
        self.settings = settings

    def _endpoint_and_headers(self) -> tuple[str, dict[str, str]]:
        """Build the request URL and auth headers without exposing the secret."""
        if not self.settings.base_url or not self.settings.model:
            raise AIProviderError("AI provider config is missing a non-empty 'base_url' or 'model' value.")
        api_key = _read_api_key(self.settings)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.provider == "dial":
            if not api_key:
                raise AIProviderError("No DIAL API key was found in the macOS Keychain.")
            version = self.settings.api_version or _DEFAULT_API_VERSION
            url = (
                f"{self.settings.base_url}/openai/deployments/{self.settings.model}"
                f"/chat/completions?api-version={version}"
            )
            headers["Api-Key"] = api_key
            return url, headers

        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if self.settings.api_version:
            url = (
                f"{self.settings.base_url}/openai/deployments/{self.settings.model}"
                f"/chat/completions?api-version={self.settings.api_version}"
            )
        else:
            url = f"{self.settings.base_url}/v1/chat/completions"
        return url, headers

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.0,
        retry_delays: tuple[int, ...] = _DEFAULT_RETRY_DELAYS,
    ) -> str:
        """Execute a chat-completions call with retry on transient HTTP/network errors.

        Args:
            messages: OpenAI-style chat message list (text or multimodal content).
            temperature: Sampling temperature.
            retry_delays: Backoff delays in seconds between retry attempts.

        Returns:
            Assistant message text content.

        Raises:
            AIProviderError: On missing config/credentials, HTTP/network failure, or bad JSON.
        """
        url, headers = self._endpoint_and_headers()
        payload: dict[str, Any] = {"messages": messages, "temperature": temperature}
        if self.settings.provider != "dial":
            payload["model"] = self.settings.model
        body = json.dumps(payload).encode("utf-8")

        last_error = "no attempt"
        for delay in (*retry_delays, None):
            request = urllib.request.Request(url, data=body, method="POST", headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=self.settings.timeout_seconds) as response:
                    reply = json.loads(response.read().decode("utf-8"))
                return str(reply["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code not in (408, 429) and exc.code < 500:
                    break
            except (urllib.error.URLError, HTTPException, OSError, TimeoutError) as exc:
                last_error = type(exc).__name__
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                raise AIProviderError(f"AI provider response was not parsable: {exc}.") from None
            if delay is not None:
                time.sleep(delay)
        raise AIProviderError(f"AI provider request failed: {last_error}.")


def resolve_provider(config: dict, *, timeout_override: int | None = None) -> AIProvider:
    """Instantiate the configured AI provider client.

    Args:
        config: Loaded vault configuration.
        timeout_override: Optional request timeout override in seconds.

    Returns:
        Configured `AIProvider` instance.
    """
    settings = load_provider_config(config)
    if timeout_override is not None:
        settings = ProviderConfig(
            provider=settings.provider,
            enabled=settings.enabled,
            base_url=settings.base_url,
            model=settings.model,
            api_version=settings.api_version,
            keychain_service=settings.keychain_service,
            api_key_env=settings.api_key_env,
            timeout_seconds=timeout_override,
        )
    return OpenAICompatibleProvider(settings)
