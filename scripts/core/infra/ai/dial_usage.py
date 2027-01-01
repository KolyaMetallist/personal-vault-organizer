"""Collect a private snapshot of the configured DIAL deployment's limits."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts.core.infra import common, fs_safe
from scripts.core.infra.ai import ai_provider

logger = logging.getLogger(__name__)

_NoRedirect = ai_provider.NoRedirectHandler


class DialUsageError(Exception):
    """Raised when a DIAL usage snapshot cannot be created."""


def _fetch(url: str, api_key: str, timeout: int) -> dict[str, Any]:
    """Fetch one endpoint, returning its JSON or a safe error description."""
    request = urllib.request.Request(url, headers={"Api-Key": api_key}, method="GET")
    try:
        with urllib.request.build_opener(ai_provider.NoRedirectHandler()).open(request, timeout=timeout) as response:
            status = response.status
            raw = response.read().decode("utf-8").replace(api_key, "[REDACTED]")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"status": status, "error": "Response is not a JSON object"}
        return {"status": status, "data": data}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "error": f"HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {"error": f"Request failed: {type(exc).__name__}"}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"error": "Response is not valid UTF-8 JSON"}


def create_snapshot(config: common.VaultConfigInput, report: Path) -> bool:
    """Query user statistics and configured model limits, then write a private report.

    Args:
        config: Loaded project configuration.
        report: Path for a new report; existing files are never overwritten.

    Returns:
        True when the configured deployment returned recognizable limit statistics.

    Raises:
        DialUsageError: If configuration, credentials, or report creation fails.
    """
    settings = ai_provider.load_provider_config(config)
    if settings.provider != "dial":
        raise DialUsageError("The configured AI provider is not DIAL.")
    parsed = urllib.parse.urlsplit(settings.base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not settings.model
    ):
        raise DialUsageError("DIAL requires a valid HTTPS base_url without credentials or query, and a model.")
    api_key = ai_provider.read_api_key(settings)
    if not api_key:
        raise DialUsageError("No DIAL API key found in the configured Keychain service or environment variable.")

    model_path = f"/v1/deployments/{urllib.parse.quote(settings.model, safe='')}/limits"
    endpoints = ("/v1/user/limits", "/v1/user/usage", model_path)
    results = {path: _fetch(settings.base_url + path, api_key, settings.timeout_seconds) for path in endpoints}
    model_result = results[model_path]
    model_data = model_result.get("data")
    if isinstance(model_data, dict) and not any(
        name.endswith(("TokenStats", "RequestStats", "CostStats")) for name in model_data
    ):
        model_result["error"] = "Response does not contain recognizable deployment limit statistics"
    snapshot = {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "base_url": settings.base_url,
        "model": settings.model,
        "endpoints": results,
    }
    try:
        fs_safe.write_new_private_json(report, snapshot, create_parents=False)
    except OSError as exc:
        raise DialUsageError(f"Cannot create private report {report}: {exc}") from exc
    for path, result in results.items():
        logger.info("%s: %s", path, result.get("error", "HTTP " + str(result.get("status"))))
    logger.info("Report: %s", report)
    return "data" in model_result and "error" not in model_result
