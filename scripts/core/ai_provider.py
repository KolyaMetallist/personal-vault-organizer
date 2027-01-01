"""Backward-compatible alias for `scripts.core.infra.ai.ai_provider`."""

from __future__ import annotations

import sys as _sys

from scripts.core.infra.ai import ai_provider as _impl

_sys.modules[__name__] = _impl
