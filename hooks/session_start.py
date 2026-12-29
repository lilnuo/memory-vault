#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

from hooks._state import extract_scopes, load_hook_state, save_hook_state  # noqa: E402
from lib.store import MemoryStore, format_startup_bundle  # noqa: E402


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
            max_pinned=8,
            max_index=20,
            max_chars=2200,
        )
        if not pinned_full and not indexed:
            print("{}")
            return

        state = load_hook_state(payload)
        injected = set(state["injectedIds"])
        injected.update(int(m["id"]) for m in pinned_full)
        save_hook_state(payload, injected_ids=injected, last_initial_num_steps=0)

        text = format_startup_bundle(pinned_full, indexed, reason="SessionStart")
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": text,
                            }
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[memory-vault SessionStart] {exc}\n")
        print("{}")


if __name__ == "__main__":
    main()
