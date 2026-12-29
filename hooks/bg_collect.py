#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

from lib.facets import classify_implicit_observation, extract_explicit_remember  # noqa: E402
from lib.store import MemoryStore, contains_secret, normalize_scope  # noqa: E402

MAX_TRANSCRIPT_CHUNK_BYTES = 256 * 1024
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

FORGET_PATTERNS = [
    re.compile(r"^(?:请)?(?:忘掉|忘记|删掉记忆|删除记忆|别再记(?:着|住)?)(?:关于)?[：:，,\s]*(.+)$"),
    re.compile(r"^(?:please\s+)?forget(?:\s+about|\s+that)?[:,\s]+(.+)$", re.IGNORECASE),
]

META_IGNORE_RE = re.compile(
    r"(?:记进记忆库|记忆库|插件|列出.*记忆|memory_save|memory_list|memory_delete|memory_observe)",
    re.IGNORECASE,
)

PITFALL_SIGNAL_RE = re.compile(
    r"(?:根因|原因|踩坑|避坑|冲突|权限|缺失|失败|报错|修复|解决|兼容|版本|"
    r"root cause|workaround|fixed|conflict|permission denied|not found|incompatible|enoent|eaddrinuse)",
    re.IGNORECASE,
)

TRIVIAL_CMD_RE = re.compile(r"^\s*(?:ls|pwd|cat|head|tail|grep|rg|find|which|echo|true|false)\b")


def _state_path(store: MemoryStore) -> Path:
    return store.db_path.parent / "collector_state.json"


def _load_state(path: Path) -> Dict[str, Dict[str, int]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Dict[str, int]] = {}
        for k, v in data.items():
            if isinstance(v, dict):
                out[str(k)] = {
                    "byte_offset": int(v.get("byte_offset", 0)),
                    "last_step_index": int(v.get("last_step_index", -1)),
                }
            elif isinstance(v, int):
                out[str(k)] = {"byte_offset": 0, "last_step_index": int(v)}
        return out
    except Exception:  # noqa: BLE001
        return {}


def _save_state(path: Path, state: Dict[str, Dict[str, int]]) -> None:
    if len(state) > 200:
        keys = list(state.keys())[-200:]
        state = {k: state[k] for k in keys}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _read_transcript_chunk(transcript_path: Path, from_offset: int) -> Tuple[List[Dict[str, Any]], int]:
    """Read up to MAX_TRANSCRIPT_CHUNK_BYTES of complete JSONL lines from byte offset."""
    if not transcript_path.exists():
        return [], from_offset
    size = transcript_path.stat().st_size
    start = from_offset if (0 <= from_offset <= size) else 0
    if start >= size:
        return [], start

    with transcript_path.open("rb") as fh:
        fh.seek(start)
        raw = fh.read(min(MAX_TRANSCRIPT_CHUNK_BYTES, size - start))

    if not raw:
        return [], start

    consumed = len(raw)
    if start + len(raw) < size:
        last_nl = raw.rfind(b"\n")
        if last_nl >= 0:
            consumed = last_nl + 1

    text = raw[:consumed].decode("utf-8", errors="ignore")
    entries: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue

    return entries, start + consumed


def _extract_user_text(raw_content: str) -> str:
    m = USER_REQ_RE.search(raw_content or "")
    text = m.group(1) if m else (raw_content or "")
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_question_only(text: str) -> bool:
    if text.endswith(("?", "？")):
        if not re.search(r"(?:记住|以后一律|我习惯|我偏好|always use|never use|i prefer)", text, re.IGNORECASE):
            return True
    if re.search(r"(?:吗|呢|怎么|为什么|是不是|能不能)\s*[？?]?$", text):
        if not re.search(r"(?:记住|以后一律|我习惯|我偏好)", text):
            return True
    return False


def _turn_already_managed_memory(turn_steps: List[Dict[str, Any]]) -> bool:
    for step in turn_steps:
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in step.get("tool_calls") or []:
            name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            if name in ("memory_save", "memory_delete", "memory_observe"):
                return True
            if name == "call_mcp_tool" and any(t in str(args) for t in ("memory_save", "memory_delete", "memory_observe")):
                return True
    return False


def _extract_forget_query(user_text: str) -> Optional[str]:
    if not user_text or len(user_text) > 200:
        return None
    for pat in FORGET_PATTERNS:
        m = pat.match(user_text.strip())
        if m and m.group(1):
            q = m.group(1).strip(" 。！？.!?,，")
            if len(q) >= 2:
                return q
    return None


def _extract_error_snippet(content: str) -> str:
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip()]
    filtered = [
        ln for ln in lines
        if not ln.startswith(("Created At:", "Completed At:", "Command:", "CommandLine:"))
    ]
    for ln in filtered:
        if re.search(r"(?:error|err|fail|exception|traceback|denied|not found|conflict|fatal|cannot|报错|失败|错误)", ln, re.IGNORECASE):
            return ln[:180]
    return filtered[-1][:180] if filtered else ""


def _extract_command_line(content: str) -> str:
    m = re.search(r"(?:CommandLine|Command):\s*(.+)", content or "")
    return m.group(1).strip()[:120] if m else ""


def _extract_pitfall(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str]]:
    failed_steps: List[Dict[str, Any]] = []
    recovered = False
    final_reply = ""

    for step in turn_steps:
        stype = step.get("type")
        if stype == "GENERIC" and "exit_code" in step:
            code = step.get("exit_code")
            content = str(step.get("content") or "")
            cmd = _extract_command_line(content)
            if isinstance(code, int) and code != 0:
                if cmd and TRIVIAL_CMD_RE.match(cmd):
                    continue
                failed_steps.append(step)
            elif code == 0 and failed_steps:
                recovered = True
        elif stype == "PLANNER_RESPONSE" and step.get("content"):
            final_reply = str(step.get("content"))

    if not failed_steps or not recovered or not final_reply:
        return None
    if not PITFALL_SIGNAL_RE.search(final_reply):
        return None

    err_step = failed_steps[0]
    err_content = str(err_step.get("content") or "")
    err_snippet = _extract_error_snippet(err_content)
    if not err_snippet or contains_secret(err_snippet) or contains_secret(final_reply):
        return None

    reply_lines = [
        ln.strip() for ln in final_reply.splitlines()
        if ln.strip() and not ln.strip().startswith(("```", "---", "#"))
    ]
    fix_note = " ".join(reply_lines[:2])[:220]
    if not fix_note:
        return None

    digest = hashlib.sha1(err_snippet.lower().encode("utf-8")).hexdigest()[:10]
    title = f"踩坑自动捕获: {err_snippet[:44]}" + ("..." if len(err_snippet) > 44 else "")
    content = f"现象: {err_snippet} | 处理记录: {fix_note}"
    return f"auto.pitfall.{digest}", title, content


def process_transcript(payload: Dict[str, Any]) -> Dict[str, int]:
    transcript_path = Path(payload["transcriptPath"]).expanduser()
    counts = {"saved": 0, "observed": 0, "promoted": 0, "forgotten": 0}
    if not transcript_path.exists():
        return counts

    store = MemoryStore()
    state_file = _state_path(store)
    state = _load_state(state_file)
    conv_id = str(payload.get("conversationId") or transcript_path.parent.parent.name)
    conv_state = state.get(conv_id, {"byte_offset": 0, "last_step_index": -1})
    prev_offset = int(conv_state.get("byte_offset", 0))
    last_seen_step = int(conv_state.get("last_step_index", -1))

    entries, next_offset = _read_transcript_chunk(transcript_path, prev_offset)
    if not entries:
        if next_offset != prev_offset:
            state[conv_id] = {"byte_offset": next_offset, "last_step_index": last_seen_step}
            _save_state(state_file, state)
        return counts

    turns: List[List[Dict[str, Any]]] = []
    current_turn: List[Dict[str, Any]] = []
    for e in entries:
        if e.get("type") == "USER_INPUT" and current_turn:
            turns.append(current_turn)
            current_turn = [e]
        else:
            current_turn.append(e)
    if current_turn:
        turns.append(current_turn)

    workspaces = payload.get("workspacePaths") or []
    raw_scope = workspaces[0] if workspaces else (payload.get("cwd") or "global")
    project_scope = normalize_scope(raw_scope)

    max_step_idx = last_seen_step

    for turn in turns:
        turn_max = max(int(e.get("step_index", -1)) for e in turn)
        if turn_max > max_step_idx:
            max_step_idx = turn_max
        if turn_max >= 0 and turn_max <= last_seen_step:
            continue

        if _turn_already_managed_memory(turn):
            continue

        user_step = next((e for e in turn if e.get("type") == "USER_INPUT"), None)
        if user_step:
            user_text = _extract_user_text(str(user_step.get("content") or ""))
            forget_q = _extract_forget_query(user_text)
            if forget_q:
                hits = store.search(forget_q, scopes=[project_scope], include_global=True, limit=2, record_hits=False)
                if hits:
                    store.delete(memory_id=hits[0]["id"], forget=True)
                    counts["forgotten"] += 1
                continue

            if not contains_secret(user_text) and not META_IGNORE_RE.search(user_text) and not _looks_like_question_only(user_text):
                # 1. Explicit remember directive -> direct save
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
                    )
                    if action in ("created", "updated"):
                        counts["saved"] += 1
                else:
                    # 2. Implicit preference -> stage into cross-session observation pool (needs >=2 distinct dialogs)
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

        # 3. Confirmed command failure -> recovery pitfall
        pitfall = _extract_pitfall(turn)
        if pitfall:
            key, title, content = pitfall
            _, action = store.save(
                category="pitfall",
                key=key,
                title=title,
                content=content,
                scope=project_scope,
                tags=["auto-captured"],
                importance=3,
                respect_tombstones=True,
            )
            if action in ("created", "updated"):
                counts["saved"] += 1

    state[conv_id] = {"byte_offset": next_offset, "last_step_index": max_step_idx}
    _save_state(state_file, state)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload-b64", required=True)
    args = parser.parse_args()
    try:
        decoded = base64.urlsafe_b64decode(args.payload_b64.encode("ascii")).decode("utf-8")
        payload = json.loads(decoded)
        process_transcript(payload)
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
