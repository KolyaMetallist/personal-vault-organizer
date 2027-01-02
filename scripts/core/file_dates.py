"""Backward-compatible alias for `scripts.core.services.file_dates`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import file_dates as _impl

_sys.modules[__name__] = _impl
