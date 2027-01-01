"""Backward-compatible alias for `scripts.core.services.plan`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import plan as _impl

_sys.modules[__name__] = _impl
