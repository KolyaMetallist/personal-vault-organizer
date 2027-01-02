"""Optional AI batch classifier for the `needs_llm` tail from `vault plan`.

Delegates HTTP transport, authentication, and retries to `ai_provider`,
so the same entry point works with DIAL (`dial_api:`) or any OpenAI-compatible
provider (`ai_api:`).
"""

from __future__ import annotations

import json
from collections import Counter

from pydantic import ValidationError

from scripts.core.domain.schemas import ClassificationSuggestion
from scripts.core.infra import common
from scripts.core.infra.ai import ai_provider

_DEFAULT_KEYCHAIN_SERVICE = ai_provider.DEFAULT_DIAL_KEYCHAIN_SERVICE
_REQUEST_TIMEOUT_SECONDS = 60


class DialApiError(Exception):
    """Raised on a missing API key, network failure, bad HTTP status, or an unparsable response."""


def is_enabled(config: common.VaultConfigInput) -> bool:
    """Check whether the optional AI batch classifier is turned on.

    Args:
        config: Parsed `config.local.yaml` mapping.

    Returns:
        True if `ai_api.enabled` or `dial_api.enabled` is set.
    """
    return ai_provider.is_enabled(config)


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


def classify_needs_llm_batch(items: list[dict], config: common.VaultConfigInput, max_chars: int = 1000) -> list[dict]:
    """Classify a batch of `needs_llm` files in a single chat-completions request.

    Args:
        items: Items to classify. Each has at least `id`, `source_path`, and
            `file_name`, and may carry `text_excerpt`. Callers must have
            already excluded every `never_send_to_llm` item before this is
            called.
        config: Parsed `config.local.yaml` mapping (`ai_api` or legacy `dial_api`).
        max_chars: Maximum number of `text_excerpt` characters sent per item.

    Returns:
        One dict per successfully validated response item, each with `id`,
        `suggested_target_rel_path`, `suggested_category`, `confidence`, and
        `rationale`. Malformed items, IDs not in `items`, and IDs returned
        more than once are skipped.

    Raises:
        DialApiError: If credentials/endpoint are missing, the request fails, or
            the top-level response body is not a parsable JSON array.
    """
    if not items:
        return []

    provider = ai_provider.resolve_provider(config, timeout_override=_REQUEST_TIMEOUT_SECONDS)
    try:
        content = provider.chat_completion(
            [{"role": "user", "content": _build_prompt(items, max_chars)}],
            temperature=0.0,
            retry_delays=(),
        )
    except ai_provider.AIProviderError as exc:
        raise DialApiError(str(exc)) from None

    try:
        suggestions = json.loads(content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DialApiError(f"DIAL API response was not parsable: {exc}.") from None
    if not isinstance(suggestions, list):
        raise DialApiError("DIAL API response did not contain a top-level JSON array.")

    requested_ids = {item["id"] for item in items}
    validated_items: list[dict] = []
    for suggestion in suggestions:
        try:
            validated = ClassificationSuggestion.model_validate(suggestion)
        except ValidationError:
            continue
        validated_items.append(validated.model_dump())
    id_counts = Counter(item["id"] for item in validated_items)
    # Drop unknown or repeated IDs so a suggestion cannot be attached to the wrong record.
    return [item for item in validated_items if item["id"] in requested_ids and id_counts[item["id"]] == 1]
