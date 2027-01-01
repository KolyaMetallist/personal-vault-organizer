"""Backward-compatible alias for `scripts.core.infra.ai.dial_usage`."""

from __future__ import annotations

import sys as _sys

from scripts.core.infra.ai import dial_usage as _impl

_sys.modules[__name__] = _impl
