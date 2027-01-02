"""Backward-compatible alias for `scripts.core.services.dedup`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import dedup as _impl

_sys.modules[__name__] = _impl
