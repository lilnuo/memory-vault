#!/usr/bin/env python3
"""Detached background transcript collector for Claude Code JSONL transcripts."""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from _common import ensure_repo_on_path  # noqa: E402

ensure_repo_on_path()

from memory_vault.facets import classify_implicit_observation, extract_explicit_remember  # noqa: E402
from memory_vault.logger import log_event  # noqa: E402
from memory_vault.pitfall_extractor import AUTO_PITFALL_IMPORTANCE, extract_pitfall_with_evidence  # noqa: E402
from memory_vault.reflect import apply_reflected_items, reflect_config_from_env, reflect_turn  # noqa: E402
from memory_vault.store import MemoryStore, _days_since, contains_secret, normalize_scope, utc_now_iso  # noqa: E402

MAX_TRANSCRIPT_BYTES_PER_RUN = 8 * 1024 * 1024
META_IGNORE_RE = re.compile(
    r"(?:记进记忆库|记忆库|记忆插件|列出.*记忆|memory_save|memory_list|memory_delete|memory_observe|memory_archive)",
    re.IGNORECASE,
)


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict) and blk.get("type") == "text":
                parts.append(str(blk.get("text") or ""))
        return "\n".join(parts)
    return ""


def _convert_claude_record(obj: Dict[str, Any], step_index: int) -> List[Dict[str, Any]]:
    """Convert one Claude Code JSONL record into canonical Memory Vault step dicts."""
    rec_type = str(obj.get("type") or "").lower()
    message = obj.get("message") if isinstance(obj.get("message"), dict) else obj
    role = str(message.get("role") or rec_type).lower()
    content = message.get("content")
    out: List[Dict[str, Any]] = []

    if rec_type == "user" or role == "user":
        if isinstance(content, list):
            tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            if tool_results:
                for tr in tool_results:
                    tr_text = _content_to_text(tr.get("content"))
                    is_err = bool(tr.get("is_error"))
                    out.append(
                        {
                            "type": "GENERIC",
                            "step_index": step_index,
                            "exit_code": 1 if is_err else 0,
                            "content": tr_text,
                        }
                    )
                return out
        user_txt = _content_to_text(content).strip()
        if user_txt:
            out.append({"type": "USER_INPUT", "step_index": step_index, "content": user_txt})
        return out

    if rec_type == "assistant" or role == "assistant":
        tcs: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        if isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "tool_use":
                    tcs.append(
                        {
                            "name": str(blk.get("name") or ""),
                            "args": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                        }
                    )
        else:
            text_parts.append(_content_to_text(content))
        reply_text = "\n".join(p for p in text_parts if p).strip()
        if reply_text or tcs:
            out.append(
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": step_index,
                    "content": reply_text,
                    "tool_calls": tcs,
                }
            )
    return out


def _read_jsonl_lines(transcript_path: Path, from_offset: int) -> Tuple[List[Tuple[int, Dict[str, Any]]], int]:
    size = transcript_path.stat().st_size
    start = from_offset if (0 <= from_offset <= size) else 0
    entries: List[Tuple[int, Dict[str, Any]]] = []
    offset = start
    with transcript_path.open("rb") as fh:
        fh.seek(start)
        while offset - start < MAX_TRANSCRIPT_BYTES_PER_RUN:
            line = fh.readline()
            if not line or not line.endswith(b"\n"):
                break
            line_start = offset
            offset += len(line)
            text = line.decode("utf-8", errors="ignore").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append((line_start, obj))
    return entries, offset


@contextmanager
def _collector_lock(store: MemoryStore) -> Iterator[None]:
    lock_path = store.db_path.parent / "collector.lock"
    fh = open(lock_path, "a+")
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        fh.close()


def _load_state(path: Path) -> Dict[str, Dict[str, int]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(path: Path, state: Dict[str, Dict[str, int]]) -> None:
    if len(state) > 200:
        keys = list(state.keys())[-200:]
        state = {k: state[k] for k in keys}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def process_claude_transcript(payload: Dict[str, Any]) -> Dict[str, int]:
    counts = {"saved": 0, "observed": 0, "promoted": 0, "archived": 0}
    raw_path = (payload.get("transcript_path") or "").strip()
    if not raw_path:
        return counts
    transcript_path = Path(raw_path).expanduser()
    if not transcript_path.is_file():
        return counts

    store = MemoryStore()
    with _collector_lock(store):
        state_file = store.db_path.parent / "collector_state.json"
        state = _load_state(state_file)
        conv_id = f"claude:{payload.get('session_id') or transcript_path.stem}"
        conv_state = state.get(conv_id, {"byte_offset": 0, "last_step_index": -1})
        prev_offset = int(conv_state.get("byte_offset", 0))
        last_idx = int(conv_state.get("last_step_index", -1))

        entries, next_offset = _read_jsonl_lines(transcript_path, prev_offset)
        if not entries:
            return counts

        steps: List[Dict[str, Any]] = []
        max_idx = last_idx
        for rel_i, (_line_off, obj) in enumerate(entries):
            idx = last_idx + 1 + rel_i
            if idx > max_idx:
                max_idx = idx
            steps.extend(_convert_claude_record(obj, idx))

        turns: List[List[Dict[str, Any]]] = []
        current: List[Dict[str, Any]] = []
        for s in steps:
            if s.get("type") == "USER_INPUT" and current:
                turns.append(current)
                current = []
            current.append(s)
        if current:
            turns.append(current)

        scope = normalize_scope(payload.get("cwd") or "global")
        reflect_cfg = reflect_config_from_env()

        for turn in turns:
            pitfall_saved = False
            user_step = next((s for s in turn if s.get("type") == "USER_INPUT"), None)
            if user_step:
                user_text = str(user_step.get("content") or "").strip()
                if user_text and not contains_secret(user_text):
                    explicit = extract_explicit_remember(user_text)
                    if explicit:
                        key, title, content, tags = explicit
                        _, action = store.save(
                            category="preference",
                            key=key,
                            title=title,
                            content=content,
                            scope="global",
                            tags=tags,
                            importance=4,
                            respect_tombstones=True,
                            on_similar="merge",
                        )
                        if action in ("created", "updated", "merged"):
                            counts["saved"] += 1
                    elif not META_IGNORE_RE.search(user_text):
                        obs = classify_implicit_observation(user_text)
                        if obs:
                            facet_key, title, content, tags = obs
                            res = store.observe(
                                facet_key=facet_key,
                                category="preference",
                                title=title,
                                content=content,
                                scope="global",
                                conversation_id=conv_id,
                                sample=user_text,
                                tags=tags,
                                promote_threshold=2,
                                importance=4,
                            )
                            if res.get("action") == "promoted":
                                counts["promoted"] += 1
                            elif res.get("action") == "observing":
                                counts["observed"] += 1

            pitfall = extract_pitfall_with_evidence(turn)
            if pitfall:
                key, title, content, _err_snippet, evidence = pitfall
                if not store.get_many(keys=[key], record_hits=False):
                    _, action = store.save(
                        category="pitfall",
                        key=key,
                        title=title,
                        content=content,
                        evidence=evidence,
                        scope=scope,
                        tags=["auto-captured"],
                        importance=AUTO_PITFALL_IMPORTANCE,
                        respect_tombstones=True,
                        evidence_policy="reject",
                    )
                    if action in ("created", "updated", "merged"):
                        counts["saved"] += 1
                        pitfall_saved = True

            if reflect_cfg is not None and not pitfall_saved:
                try:
                    items = reflect_turn(turn, reflect_cfg)
                    if items:
                        rc = apply_reflected_items(
                            store,
                            items,
                            scope=scope,
                            conversation_id=conv_id,
                            min_confidence=reflect_cfg.min_confidence,
                        )
                        counts["saved"] += rc["saved"]
                        counts["observed"] += rc["observed"]
                        counts["promoted"] += rc["promoted"]
                except Exception as exc:  # noqa: BLE001
                    log_event(
                        "claude_reflect_turn_failed",
                        component="bg_collect_claude",
                        level=logging.WARNING,
                        error=str(exc),
                    )

        last_sweep = store.get_meta("last_archive_sweep_at")
        now_dt = datetime.now(timezone.utc)
        if not last_sweep or _days_since(last_sweep, now_dt) >= 1.0:
            sweep = store.auto_archive_stale(now_dt=now_dt)
            counts["archived"] += int(sweep.get("archived_count", 0))
            store.set_meta("last_archive_sweep_at", utc_now_iso())

        state[conv_id] = {"byte_offset": next_offset, "last_step_index": max_idx}
        _save_state(state_file, state)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload-b64", required=True)
    args = parser.parse_args()
    try:
        decoded = base64.urlsafe_b64decode(args.payload_b64.encode("ascii")).decode("utf-8")
        process_claude_transcript(json.loads(decoded))
    except Exception as exc:  # noqa: BLE001
        log_event(
            "claude_bg_collect_failed",
            component="bg_collect_claude",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )


if __name__ == "__main__":
    main()
