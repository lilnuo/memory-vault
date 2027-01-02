#!/usr/bin/env python3
"""Claude Code SessionStart hook: injects ★5 core memories and ★4 compact index."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from _common import emit_hook_context, extract_scopes, load_session_injected_ids, save_session_injected_ids  # noqa: E402
from memory_vault.logger import log_event  # noqa: E402
from memory_vault.store import MemoryStore, format_startup_bundle  # noqa: E402


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return

    try:
        store = MemoryStore()
        scopes = extract_scopes(payload)
        pinned_full, indexed = store.get_startup_bundle(
            scopes=scopes,
            include_child_scopes=True,
            max_pinned=8,
            max_index=20,
            max_chars=2200,
        )
        if not pinned_full and not indexed:
            print("{}")
            return

        session_id = str(payload.get("session_id") or "default")
        injected = load_session_injected_ids(store, session_id)
        injected.update(int(m["id"]) for m in pinned_full)
        save_session_injected_ids(store, session_id, injected)

        text = format_startup_bundle(pinned_full, indexed, reason="SessionStart")
        emit_hook_context("SessionStart", text)
    except Exception as exc:  # noqa: BLE001
        log_event(
            "claude_session_start_failed",
            component="claude_session_start",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )
        print("{}")


if __name__ == "__main__":
    main()
