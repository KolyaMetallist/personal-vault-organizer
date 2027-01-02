"""Backward-compatible alias for `scripts.core.services.gdrive_import`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import gdrive_import as _impl

_sys.modules[__name__] = _impl
