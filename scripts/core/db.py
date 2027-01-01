"""Backward-compatible alias for `scripts.core.infra.db`."""

from __future__ import annotations

import sys as _sys

from scripts.core.infra import db as _impl

_sys.modules[__name__] = _impl
