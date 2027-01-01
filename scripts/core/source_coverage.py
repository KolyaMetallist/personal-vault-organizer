"""Backward-compatible alias for `scripts.core.services.source_coverage`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import source_coverage as _impl

_sys.modules[__name__] = _impl
