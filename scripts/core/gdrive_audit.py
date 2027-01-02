"""Backward-compatible alias for `scripts.core.services.gdrive_audit`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import gdrive_audit as _impl

_sys.modules[__name__] = _impl
