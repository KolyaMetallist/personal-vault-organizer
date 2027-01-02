"""Backward-compatible alias for `scripts.core.services.index_recovery`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import index_recovery as _impl

_sys.modules[__name__] = _impl
