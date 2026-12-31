#!/usr/bin/env python3
"""Antigravity Sidecar entry wrapper delegating to `memory_vault.sidecar`."""
from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent.parent)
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
