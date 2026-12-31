#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


def _find_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here.parent.parent.parent):
        if (cand / "memory_vault").is_dir():
            return cand
    return here.parent


PLUGIN_ROOT = _find_root()
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from memory_vault.facets import assess_evidence, classify_implicit_observation, extract_explicit_remember  # noqa: E402
from memory_vault.logger import log_event  # noqa: E402
from memory_vault.store import MemoryStore, _days_since, contains_secret, normalize_scope, utc_now_iso  # noqa: E402

# Upper bound per Stop run (whole lines only); a turn cut by the cap is deferred to the next run.
MAX_TRANSCRIPT_BYTES_PER_RUN = 8 * 1024 * 1024
AUTO_PITFALL_IMPORTANCE = 2  # below the SessionStart threshold (★3); recalled only on relevance
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

FORGET_PATTERNS = [
    re.compile(r"^(?:请)?(?:忘掉|忘记|删掉记忆|删除记忆|别再记(?:着|住)?)(?:关于)?[：:，,\s]*(.+)$"),
    re.compile(r"^(?:please\s+)?forget(?:\s+about|\s+that)?[:,\s]+(.+)$", re.IGNORECASE),
]

META_IGNORE_RE = re.compile(
    r"(?:记进记忆库|记忆库|记忆插件|列出.*记忆|memory_save|memory_list|memory_delete|memory_observe|memory_archive)",
    re.IGNORECASE,
)

PITFALL_SIGNAL_RE = re.compile(
    r"(?:根因|原因|踩坑|避坑|冲突|权限|缺失|失败|报错|修复|解决|兼容|版本|"
    r"root cause|workaround|fixed|conflict|permission denied|not found|incompatible|enoent|eaddrinuse)",
    re.IGNORECASE,
)

TRIVIAL_CMD_RE = re.compile(r"^\s*(?:ls|pwd|cat|head|tail|grep|rg|find|which|echo|true|false)\b")

# Commands whose exit code 1 means "no match / differs", not an error.
EXIT1_OK_CMD_RE = re.compile(r"(?:^|[;&|(]\s*)(?:diff|grep|egrep|fgrep|rg|cmp|test|\[)\s")

# A line must look like a genuine error to be recorded as the symptom (no fallback to random output).
ERROR_LINE_RE = re.compile(
    r"(?:\berror\b|[A-Za-z]+(?:Error|Exception)\b|\bfatal\b|exception|traceback|denied|not found|no such file|\bcannot\b|can't|"
    r"\bfailed\b|\bfailure\b|refused|timed out|\bunable to\b|报错|失败|错误|找不到|拒绝|无法)",
    re.IGNORECASE,
)
EXC_LINE_RE = re.compile(r"^(?:[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)|AssertionError|KeyError|StopIteration)\b:?")
NOISE_LINE_PREFIXES = (
    "Created At:", "Completed At:", "Command:", "CommandLine:", "Command exited with code",
    "Command output:", "The tool's output was truncated", "Output:",
)

# A reply sentence must state a cause or a concrete change to count as the pitfall's resolution.
# Bare claims like "已修复" / "解决了" carry no reusable knowledge and are deliberately excluded.
CAUSE_FIX_RE = re.compile(
    r"(?:根因|原因是|原因在于|是因为|由于|导致|改成|改为|换成|改用|应该用|需要先|避坑|绕过|规避|"
    r"\b(?:root cause|because|caused by|fixed by|the fix|workaround|solution|resolved by)\b)",
    re.IGNORECASE,
)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])\s*|\n+")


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
    except Exception as exc:  # noqa: BLE001
        log_event(
            "collector_state_load_failed",
            component="bg_collect",
            level=logging.WARNING,
            exc_info=True,
            path=str(path),
            error=str(exc),
        )
        return {}


def _save_state(path: Path, state: Dict[str, Dict[str, int]]) -> None:
    if len(state) > 200:
        keys = list(state.keys())[-200:]
        state = {k: state[k] for k in keys}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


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
    lines = [ln for ln in lines if not ln.startswith(NOISE_LINE_PREFIXES)]
    # Python tracebacks: the informative line is the final `SomeError: message`, not the header.
    if any(ln.startswith("Traceback (most recent call last)") for ln in lines):
        for ln in reversed(lines):
            if EXC_LINE_RE.match(ln):
                return ln[:180]
    for ln in lines:
        if ln.startswith("Traceback (most recent call last)") or ln.startswith("File \""):
            continue
        if ERROR_LINE_RE.search(ln):
            return ln[:180]
    return ""


def _extract_command_line(content: str) -> str:
    m = re.search(r"(?:CommandLine|Command):\s*(.+)", content or "")
    return m.group(1).strip()[:120] if m else ""


def _decode_tool_arg(value: Any) -> str:
    """Transcript tool-call args are JSON-encoded strings (e.g. '"ls -la"')."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except (ValueError, TypeError):
            pass
        return value
    return "" if value is None else str(value)


def _clean_markdown(text: str) -> str:
    text = MD_LINK_RE.sub(r"\1", text or "")
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _distill_fix_note(final_reply: str) -> str:
    """Keep only reply sentences that state a cause or a fix (never the opening chatter)."""
    picked: List[str] = []
    in_code = False
    for raw_line in (final_reply or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code or stripped.startswith(("#", "|", ">", "---")):
            continue
        for sent in SENTENCE_SPLIT_RE.split(raw_line):
            s = _clean_markdown(sent)
            if len(s) < 8 or not CAUSE_FIX_RE.search(s):
                continue
            if s not in picked:
                picked.append(s)
            if len(picked) >= 2:
                break
        if len(picked) >= 2:
            break
    return " ".join(picked)[:260]


def _is_real_failure(code: Any, cmd: str) -> bool:
    if not isinstance(code, int) or code == 0:
        return False
    if cmd and TRIVIAL_CMD_RE.match(cmd):
        return False
    if code == 1 and cmd and EXIT1_OK_CMD_RE.search(cmd):
        return False
    return True


FILE_ANCHOR_RE = re.compile(
    r'(?:File\s+"([^"]+)"|(?<![A-Za-z0-9_])((?:\./|\.\./|[\w.\-]+/)*[\w\-]+\.(?:py|ts|tsx|js|jsx|mjs|json|ya?ml|toml|sh|sql|css|html|go|rs|java))\b)'
)


def _extract_file_anchor(cmd: str, output: str) -> str:
    for text in (output or "", cmd or ""):
        m = FILE_ANCHOR_RE.search(text)
        if m:
            candidate = (m.group(1) or m.group(2) or "").strip()
            if candidate and not candidate.startswith("http"):
                return candidate[:100]
    return ""


def _extract_pitfall_with_evidence(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str, str, str]]:
    """Return (key, title, content, error_snippet, evidence) for a failure -> recovery -> explained-fix turn."""
    failed_steps: List[Tuple[str, Dict[str, Any]]] = []
    recovered = False
    final_reply = ""
    pending_cmds: List[str] = []

    for step in turn_steps:
        stype = step.get("type")
        if stype == "PLANNER_RESPONSE":
            for tc in step.get("tool_calls") or []:
                if str(tc.get("name") or "") == "run_command":
                    pending_cmds.append(_decode_tool_arg((tc.get("args") or {}).get("CommandLine")))
            if step.get("content"):
                final_reply = str(step.get("content"))
        elif stype == "GENERIC" and "exit_code" in step:
            code = step.get("exit_code")
            content = str(step.get("content") or "")
            cmd = pending_cmds.pop(0) if pending_cmds else _extract_command_line(content)
            if _is_real_failure(code, cmd):
                failed_steps.append((cmd, step))
            elif code == 0 and failed_steps:
                recovered = True

    if not failed_steps or not recovered or not final_reply:
        return None
    if not PITFALL_SIGNAL_RE.search(final_reply):
        return None

    err_snippet = ""
    failed_cmd = ""
    failed_output = ""
    for cmd, err_step in failed_steps:
        out = str(err_step.get("content") or "")
        err_snippet = _extract_error_snippet(out)
        if err_snippet:
            failed_cmd = cmd
            failed_output = out
            break
    if not err_snippet or contains_secret(err_snippet) or contains_secret(final_reply) or contains_secret(failed_cmd):
        return None

    fix_note = _distill_fix_note(final_reply)
    if not fix_note:
        return None

    ev_parts: List[str] = []
    if failed_cmd:
        ev_parts.append(f"cmd: {failed_cmd[:100]}")
    file_anchor = _extract_file_anchor(failed_cmd, failed_output)
    if file_anchor:
        ev_parts.append(f"file: {file_anchor}")
    ev_parts.append(f"err: {err_snippet[:140]}")
    evidence = " | ".join(ev_parts)[:320]

    digest = hashlib.sha1(err_snippet.lower().encode("utf-8")).hexdigest()[:10]
    title = f"踩坑自动捕获: {err_snippet[:44]}" + ("..." if len(err_snippet) > 44 else "")
    content = f"现象: {err_snippet} | 根因/处理: {fix_note}"

    if not assess_evidence("pitfall", title, content, evidence)["grounded"]:
        return None

    return f"auto.pitfall.{digest}", title, content, err_snippet, evidence


def _extract_pitfall(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str, str]]:
    """Return (key, title, content, error_snippet) for a failure -> recovery -> explained-fix turn."""
    res = _extract_pitfall_with_evidence(turn_steps)
    if res is None:
        return None
    return res[0], res[1], res[2], res[3]


def _covered_by_existing(
    store: MemoryStore,
    key: str,
    err_snippet: str,
    scope: str,
    *,
    title: str = "",
    content: str = "",
) -> bool:
    """Skip if this key already exists (never overwrite promoted/curated/archived edits) or a
    curated/similar pitfall already documents the same symptom."""
    if store.get_many(keys=[key], record_hits=False):
        return True
    probe = re.sub(r"\s+", " ", err_snippet).strip().lower()[:40]
    hits = store.search(
        err_snippet,
        category="pitfall",
        scopes=[scope],
        include_global=True,
        limit=5,
        record_hits=False,
    )
    for h in hits:
        if "auto-captured" in (h.get("tags") or []):
            continue
        body = re.sub(r"\s+", " ", f"{h.get('title', '')} {h.get('content', '')}").lower()
        if (len(probe) >= 12 and probe in body) or int(h.get("specific_match_count", 0)) >= 4:
            return True
    similar = store.find_similar(
        title=title or err_snippet,
        content=content or err_snippet,
        category="pitfall",
        scope=scope,
        include_global=True,
        threshold=0.62,
        limit=3,
    )
    for cand in similar:
        # Curated pitfalls cover similar auto-captures; another auto-capture only covers
        # if the error symptom itself (title/snippet) matches closely.
        if "auto-captured" not in (cand.get("tags") or []):
            return True
        if err_snippet.lower()[:28] in (cand.get("content") or "").lower():
            return True
    return False


def _read_transcript_lines(
    transcript_path: Path, from_offset: int
) -> Tuple[List[Tuple[int, Dict[str, Any]]], int, bool, bool]:
    """Read complete JSONL lines starting at `from_offset`.

    Returns (entries with their starting byte offset, next offset, capped, partial_tail).
    Only newline-terminated lines are consumed, so a line still being written at EOF is
    re-read on the next run instead of being skipped. Lines are never split mid-way.
    """
    if not transcript_path.exists():
        return [], from_offset, False, False
    size = transcript_path.stat().st_size
    start = from_offset if (0 <= from_offset <= size) else 0
    entries: List[Tuple[int, Dict[str, Any]]] = []
    offset = start
    capped = False
    partial_tail = False
    with transcript_path.open("rb") as fh:
        fh.seek(start)
        while True:
            if offset - start >= MAX_TRANSCRIPT_BYTES_PER_RUN:
                capped = True
                break
            line = fh.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                partial_tail = True  # writer is mid-line; re-read it next run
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
    return entries, offset, capped, partial_tail


def _turn_is_final(turn: List[Dict[str, Any]]) -> bool:
    """A turn is complete once its last step is a model reply that issued no further tool calls."""
    last = turn[-1]
    return last.get("type") == "PLANNER_RESPONSE" and bool(last.get("content")) and not last.get("tool_calls")


@contextmanager
def _collector_lock(store: MemoryStore) -> Iterator[None]:
    """Serialize collectors: concurrent Stop hooks would otherwise race on collector_state.json."""
    lock_path = store.db_path.parent / "collector.lock"
    fh = open(lock_path, "a+")
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:  # non-POSIX: best effort
            pass
        yield
    finally:
        fh.close()  # releases the flock


def process_transcript(payload: Dict[str, Any]) -> Dict[str, int]:
    transcript_path = Path(payload["transcriptPath"]).expanduser()
    counts = {"saved": 0, "observed": 0, "promoted": 0, "forgotten": 0, "archived": 0}
    if not transcript_path.exists():
        return counts

    store = MemoryStore()
    with _collector_lock(store):
        return _process_locked(store, transcript_path, payload, counts)


def _process_locked(
    store: MemoryStore,
    transcript_path: Path,
    payload: Dict[str, Any],
    counts: Dict[str, int],
) -> Dict[str, int]:
    state_file = _state_path(store)
    state = _load_state(state_file)
    conv_id = str(payload.get("conversationId") or transcript_path.parent.parent.name)
    conv_state = state.get(conv_id, {"byte_offset": 0, "last_step_index": -1})
    prev_offset = int(conv_state.get("byte_offset", 0))
    last_seen_step = int(conv_state.get("last_step_index", -1))

    entries, next_offset, capped, partial_tail = _read_transcript_lines(transcript_path, prev_offset)
    if not entries:
        if next_offset != prev_offset:
            state[conv_id] = {"byte_offset": next_offset, "last_step_index": last_seen_step}
            _save_state(state_file, state)
        return counts

    turns: List[List[Dict[str, Any]]] = []
    turn_offsets: List[int] = []
    current_turn: List[Dict[str, Any]] = []
    for line_offset, e in entries:
        if e.get("type") == "USER_INPUT" and current_turn:
            turns.append(current_turn)
            current_turn = []
        if not current_turn:
            turn_offsets.append(line_offset)
        current_turn.append(e)
    if current_turn:
        turns.append(current_turn)

    # Defer the trailing turn if it may still be incomplete (byte cap hit, a line still being
    # written, or no final reply yet) so it is analysed as a whole on the next run: its
    # USER_INPUT and its failure -> recovery -> explanation steps must stay together.
    # Exception: a single turn larger than the per-run cap is processed as-is to avoid a stall.
    tail_incomplete = capped or partial_tail or not _turn_is_final(turns[-1])
    if tail_incomplete and not (capped and len(turns) == 1):
        next_offset = turn_offsets[-1]
        turns = turns[:-1]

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

            if not contains_secret(user_text) and not _looks_like_question_only(user_text):
                # 1. Explicit remember directive -> direct save (merge if highly similar exists).
                # Explicit directives are only skipped if they are literally meta-commands about
                # inspecting/listing the vault itself, not domain rules mentioning words like "插件".
                explicit = extract_explicit_remember(user_text)
                if explicit and not re.search(r"(?:列出.*记忆|memory_save|memory_list|memory_delete)", user_text, re.IGNORECASE):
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

        # 3. Confirmed command failure -> recovery with an explained cause/fix -> low-priority pitfall
        pitfall = _extract_pitfall_with_evidence(turn)
        if pitfall:
            key, title, content, err_snippet, evidence = pitfall
            if _covered_by_existing(store, key, err_snippet, project_scope, title=title, content=content):
                continue
            _, action = store.save(
                category="pitfall",
                key=key,
                title=title,
                content=content,
                evidence=evidence,
                scope=project_scope,
                tags=["auto-captured"],
                importance=AUTO_PITFALL_IMPORTANCE,
                respect_tombstones=True,
                evidence_policy="reject",
            )
            if action in ("created", "updated", "merged"):
                counts["saved"] += 1

    # 4. Daily background cold-memory auto-archive sweep (zero latency impact on user turns)
    last_sweep = store.get_meta("last_archive_sweep_at")
    now_dt = datetime.now(timezone.utc)
    if not last_sweep or _days_since(last_sweep, now_dt) >= 1.0:
        sweep = store.auto_archive_stale(now_dt=now_dt)
        counts["archived"] += int(sweep.get("archived_count", 0))
        store.set_meta("last_archive_sweep_at", utc_now_iso())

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
    except Exception as exc:  # noqa: BLE001
        log_event(
            "bg_collect_main_failed",
            component="bg_collect",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )


if __name__ == "__main__":
    main()
