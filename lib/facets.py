"""Compatibility alias for `memory_vault.facets` (keeps plugin/hook/test imports working)."""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import memory_vault.facets as _impl  # noqa: E402

sys.modules[__name__] = _impl
