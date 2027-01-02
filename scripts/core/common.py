"""Backward-compatible alias for `scripts.core.infra.common`."""

from __future__ import annotations

import sys as _sys

from scripts.core.infra import common as _impl

_sys.modules[__name__] = _impl
