"""Shared helpers for Claude Code lifecycle hooks."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Set


def ensure_repo_on_path() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here.parent.parent, here.parent.parent.parent):
        if (cand / "memory_vault").is_dir():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return cand
    return here.parent


ensure_repo_on_path()

from memory_vault.store import MemoryStore, normalize_scope  # noqa: E402


def extract_scopes(payload: Dict[str, Any]) -> List[str]:
    cwd = (payload.get("cwd") or "").strip()
    if not cwd:
        return []
    ns = normalize_scope(cwd)
    return [] if ns == "global" else [ns]


def _state_file(store: MemoryStore, session_id: str) -> Path:
    state_dir = store.db_path.parent / "claude_hook_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1((session_id or "default").encode("utf-8")).hexdigest()[:16]
    return state_dir / f"{digest}.json"


def load_session_injected_ids(store: MemoryStore, session_id: str) -> Set[int]:
    path = _state_file(store, session_id)
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("injectedIds"), list):
            return {int(x) for x in data["injectedIds"]}
    except Exception:  # noqa: BLE001
        pass
    return set()


def save_session_injected_ids(store: MemoryStore, session_id: str, injected_ids: Set[int]) -> None:
    path = _state_file(store, session_id)
    tmp = path.with_suffix(".json.tmp")
    payload = {"injectedIds": sorted(int(i) for i in injected_ids)}
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(str(tmp), str(path))


def emit_hook_context(hook_event_name: str, text: str) -> None:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": hook_event_name,
                    "additionalContext": text,
                }
            },
            ensure_ascii=False,
        )
    )
