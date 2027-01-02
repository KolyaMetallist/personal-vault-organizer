"""Backward-compatible alias for `scripts.core.services.content_plan`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import content_plan as _impl

_sys.modules[__name__] = _impl
