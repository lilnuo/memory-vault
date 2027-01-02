#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: injects contextually relevant memories per prompt."""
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
from memory_vault.search import is_contextually_relevant  # noqa: E402
from memory_vault.store import MemoryStore, format_memories_for_injection  # noqa: E402


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return

    prompt = (payload.get("prompt") or "").strip()
    if len(prompt) < 2:
        print("{}")
        return

    try:
        store = MemoryStore()
        scopes = extract_scopes(payload)
        session_id = str(payload.get("session_id") or "default")
        already_injected = load_session_injected_ids(store, session_id)

        hits = store.search(
            prompt,
            scopes=scopes,
            include_global=True,
            include_child_scopes=True,
            limit=6,
            drop_stopwords=True,
            exclude_ids=already_injected,
            record_hits=False,
        )

        selected = []
        total_chars = 0
        for item in hits:
            if len(selected) >= 3:
                break
            if not is_contextually_relevant(item):
                continue
            entry_len = len(item["title"]) + len(item["content"]) + 60
            if selected and total_chars + entry_len > 900:
                continue
            selected.append(item)
            total_chars += entry_len

        if not selected:
            print("{}")
            return

        store.get_many(ids=[int(m["id"]) for m in selected], record_hits=True, hit_kind="inject")
        already_injected.update(int(m["id"]) for m in selected)
        save_session_injected_ids(store, session_id, already_injected)

        text = format_memories_for_injection(
            selected,
            heading="[Memory Vault — 与当前问题相关的历史记忆]",
        )
        emit_hook_context("UserPromptSubmit", text)
    except Exception as exc:  # noqa: BLE001
        log_event(
            "claude_user_prompt_submit_failed",
            component="claude_user_prompt_submit",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )
        print("{}")


if __name__ == "__main__":
    main()
