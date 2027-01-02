#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import List


def _find_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here.parent.parent.parent):
        if (cand / "memory_vault").is_dir():
            return cand
    return here.parent


PLUGIN_ROOT = _find_root()
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from _state import extract_scopes, load_hook_state, save_hook_state  # noqa: E402
from memory_vault.logger import log_event  # noqa: E402
from memory_vault.store import MemoryStore, format_memories_for_injection, format_startup_bundle  # noqa: E402


def _is_contextually_relevant(item: dict) -> bool:
    """Require concrete domain/topic alignment rather than generic words or cross-stack collisions."""
    sources = item.get("retrieval_sources") or ["lexical"]
    if "semantic" in sources and float(item.get("semantic_score", 0.0)) >= 0.72:
        return True

    specific = item.get("specific_matched_terms") or []
    header_specific = item.get("header_specific_hits") or []
    if not specific:
        return False

    indep = int(item.get("independent_specific_count", len(specific)))
    if indep <= 0:
        return False
    # 2+ independent specific concepts (after merging overlapping CJK bigrams like 找不+不到).
    if indep >= 2:
        return True

    # Single independent specific term: must hit title/tags/key AND pass cross-stack conflict guard.
    only_term = specific[0]
    is_latin_ident = only_term.isascii() and len(only_term) >= 3
    if not (header_specific and (is_latin_ident or int(item.get("match_count", 0)) >= 2)):
        return False

    unmatched_q = item.get("unmatched_query_idents") or []
    unmatched_h = item.get("unmatched_header_idents") or []
    if len(unmatched_q) >= 2 and len(unmatched_h) >= 1:
        return False
    return True


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return

    # Only run once at the start of each user turn, never on intermediate tool-call loops.
    if int(payload.get("invocationNum", 0)) != 0:
        print("{}")
        return

    try:
        store = MemoryStore()
        scopes = extract_scopes(payload)
        state = load_hook_state(payload)
        already_injected = set(state["injectedIds"])
        prev_steps = int(state["lastInitialNumSteps"])
        current_steps = int(payload.get("initialNumSteps", prev_steps if prev_steps >= 0 else 0))

        # Detect context compaction: initialNumSteps regressed compared to previous turn.
        compacted = prev_steps >= 0 and current_steps < prev_steps

        sections: List[str] = []
        if compacted:
            already_injected = set()
            pinned_full, indexed = store.get_startup_bundle(
                scopes=scopes,
                include_child_scopes=True,
                max_pinned=8,
                max_index=20,
                max_chars=2200,
            )
            if pinned_full or indexed:
                already_injected.update(int(m["id"]) for m in pinned_full)
                sections.append(format_startup_bundle(pinned_full, indexed, reason="Compaction Sync"))

        user_input = (payload.get("lastUserInput") or "").strip()
        if len(user_input) >= 2:
            hits = store.search(
                user_input,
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
                if not _is_contextually_relevant(item):
                    continue
                entry_len = len(item["title"]) + len(item["content"]) + 60
                if selected and total_chars + entry_len > 900:
                    continue
                selected.append(item)
                total_chars += entry_len

            if selected:
                # Only increment hit_count (passive inject_count) for memories actually injected into context.
                store.get_many(ids=[int(m["id"]) for m in selected], record_hits=True, hit_kind="inject")
                already_injected.update(int(m["id"]) for m in selected)
                sections.append(
                    format_memories_for_injection(
                        selected,
                        heading="[Memory Vault — 与当前问题相关的历史记忆]",
                    )
                )

        save_hook_state(
            payload,
            injected_ids=already_injected,
            last_initial_num_steps=current_steps,
        )

        if not sections:
            print("{}")
            return

        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": "\n\n".join(sections),
                            }
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )
    except Exception as exc:  # noqa: BLE001
        log_event(
            "pre_invocation_failed",
            component="pre_invocation",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )
        print("{}")


if __name__ == "__main__":
    main()
