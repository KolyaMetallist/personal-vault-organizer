"""Backward-compatible alias for `scripts.core.domain.naming`."""

from __future__ import annotations

import sys as _sys

from scripts.core.domain import naming as _impl

_sys.modules[__name__] = _impl
