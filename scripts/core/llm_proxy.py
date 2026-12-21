"""Optional LLM proxy batch classifier for the `needs_llm` tail from `vault plan`.

The request shape built here is a reasonable best-effort guess at an OpenAI-compatible chat
completions API, since the exact deployment details of any particular proxy are not available in
this environment, and the feature stays disabled by default in `config.local.yaml`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from scripts.core import common

_DEFAULT_KEYCHAIN_SERVICE = "LLM_PROXY_API_KEY"
_API_VERSION = "2024-02-01"
_REQUEST_TIMEOUT_SECONDS = 60

_RESPONSE_ITEM_FIELDS = (
    "id",
    "suggested_target_rel_path",
    "suggested_category",
    "confidence",
    "rationale",
)


class LlmProxyError(Exception):
    """Raised on a missing API key, network failure, bad HTTP status, or an unparsable response."""


def is_enabled(config: dict) -> bool:
    """Check whether the optional LLM proxy batch classifier is turned on.

    Args:
        config: Parsed `config.local.yaml` mapping.

    Returns:
        True if `llm_proxy.enabled` is set.
    """
    return config.get("llm_proxy", {}).get("enabled", False)


def _build_prompt(items: list[dict], max_chars: int) -> str:
    """Render the batch and output instructions as a single chat prompt.

    Args:
        items: Items to classify, each with `id`, `file_name`, `source_path`,
            and an optional `text_excerpt`.
        max_chars: Maximum number of `text_excerpt` characters sent per item.

    Returns:
        The full prompt content for the chat request.
    """
    payload_items = [
        {
            "id": item["id"],
            "file_name": item["file_name"],
            "source_path": item["source_path"],
            "text_excerpt": item.get("text_excerpt", "")[:max_chars],
        }
        for item in items
    ]
    instructions = (
        "You are sorting personal archive files into destination folders. For each item in "
        "the JSON array below, decide a destination and respond with a strict JSON array only "
        "(no prose, no markdown fences) containing exactly one object per input item, each "
        'shaped as {"id": <same id as the input item>, "suggested_target_rel_path": <string>, '
        '"suggested_category": <string>, "confidence": <float between 0 and 1>, '
        '"rationale": <short string>}.'
    )
    return f"{instructions}\n\nItems:\n{json.dumps(payload_items, ensure_ascii=False)}"


def classify_needs_llm_batch(items: list[dict], config: dict, max_chars: int = 1000) -> list[dict]:
    """Classify a batch of `needs_llm` files in a single LLM proxy chat-completions request.

    Args:
        items: Items to classify. Each has at least `id`, `source_path`, and
            `file_name`, and may carry `text_excerpt`. Callers must have
            already excluded every `never_send_to_llm` item before this is
            called.
        config: Parsed `config.local.yaml` mapping; read from `config["llm_proxy"]`.
        max_chars: Maximum number of `text_excerpt` characters sent per item.

    Returns:
        One dict per successfully parsed response item, each with `id`,
        `suggested_target_rel_path`, `suggested_category`, `confidence`, and
        `rationale`. A malformed individual item is silently skipped.

    Raises:
        LlmProxyError: If the Keychain has no API key, the request fails at
            the network or HTTP-status level, or the top-level response body
            is not parsable JSON.
    """
    if not items:
        return []

    proxy_config = config.get("llm_proxy", {})
    api_key = common.read_keychain_secret(proxy_config.get("keychain_service", _DEFAULT_KEYCHAIN_SERVICE))
    if not api_key:
        raise LlmProxyError("No LLM proxy API key was found in the macOS Keychain.")

    base_url = proxy_config["base_url"].rstrip("/")
    model = proxy_config["model"]
    url = f"{base_url}/openai/deployments/{model}/chat/completions?api-version={_API_VERSION}"
    request_body = json.dumps(
        {"model": model, "messages": [{"role": "user", "content": _build_prompt(items, max_chars)}]}
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=request_body,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )

    try:
        with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
            raw_body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise LlmProxyError(f"LLM proxy API returned HTTP {exc.code}.") from None
    except urllib.error.URLError as exc:
        raise LlmProxyError(f"LLM proxy API request failed: {exc.reason}.") from None

    try:
        completion = json.loads(raw_body)
        content = completion["choices"][0]["message"]["content"]
        suggestions = json.loads(content)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise LlmProxyError(f"LLM proxy API response was not parsable: {exc}.") from None
    if not isinstance(suggestions, list):
        raise LlmProxyError("LLM proxy API response did not contain a top-level JSON array.")

    results = []
    for suggestion in suggestions:
        if not isinstance(suggestion, dict) or any(field not in suggestion for field in _RESPONSE_ITEM_FIELDS):
            continue
        results.append({field: suggestion[field] for field in _RESPONSE_ITEM_FIELDS})
    return results
