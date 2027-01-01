"""Backward-compatible alias for `scripts.core.services.passport_review`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import passport_review as _impl

_sys.modules[__name__] = _impl
