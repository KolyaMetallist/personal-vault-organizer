"""Backward-compatible alias for `scripts.core.services.scan`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import scan as _impl

_sys.modules[__name__] = _impl
