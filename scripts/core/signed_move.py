"""Backward-compatible alias for `scripts.core.services.signed_move`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import signed_move as _impl

_sys.modules[__name__] = _impl
