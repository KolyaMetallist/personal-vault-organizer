"""Backward-compatible alias for `scripts.core.services.vault_duplicates`."""

from __future__ import annotations

import sys as _sys

from scripts.core.services import vault_duplicates as _impl

_sys.modules[__name__] = _impl
