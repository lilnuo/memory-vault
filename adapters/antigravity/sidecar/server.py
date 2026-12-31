#!/usr/bin/env python3
"""Antigravity Sidecar entry wrapper delegating to `memory_vault.sidecar`."""
from __future__ import annotations

import sys
from pathlib import Path


def _find_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent.parent, here.parent.parent.parent):
        if (cand / "memory_vault").is_dir():
            return cand
    return here.parent.parent


PLUGIN_ROOT = str(_find_root())
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from memory_vault.sidecar import (  # noqa: E402, F401
    ALLOWED_HOSTNAMES,
    MAX_BODY_BYTES,
    VERSION,
    create_server,
    main,
)

if __name__ == "__main__":
    main()
