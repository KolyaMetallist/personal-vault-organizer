"""Backward-compatible alias for `scripts.core.services.apply`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import apply as _impl

_sys.modules[__name__] = _impl
