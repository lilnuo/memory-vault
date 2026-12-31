"""Compatibility alias delegating to `adapters/antigravity/hooks/_state.py`."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_TARGET = Path(__file__).resolve().parent.parent / "adapters" / "antigravity" / "hooks" / "_state.py"
_SPEC = importlib.util.spec_from_file_location("_mv_ag_state", _TARGET)
_MOD = importlib.util.module_from_spec(_SPEC)
assert _SPEC is not None and _SPEC.loader is not None
_SPEC.loader.exec_module(_MOD)
sys.modules[__name__] = _MOD
