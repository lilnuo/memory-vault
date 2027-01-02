#!/usr/bin/env python3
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

from memory_vault.facets import classify_implicit_observation, extract_explicit_remember  # noqa: E402
from memory_vault.logger import log_event  # noqa: E402
from memory_vault.reflect import apply_reflected_items, reflect_config_from_env, reflect_turn  # noqa: E402
from memory_vault.pitfall_extractor import (  # noqa: E402, F401 - re-exported for backward compatibility
    AUTO_PITFALL_IMPORTANCE,
    CAUSE_FIX_RE,
    CMD_NOT_FOUND_RE,
    EPHEMERAL_TYPO_ERR_RE,
    ERROR_LINE_RE,
    EXC_LINE_RE,
    EXIT1_OK_CMD_RE,
    FILE_ANCHOR_RE,
    INLINE_SCRIPT_RE,
    LINE_NUM_RE,
    MD_LINK_RE,
    NOISE_LINE_PREFIXES,
    PITFALL_SIGNAL_RE,
    PORT_OR_ERRNO_RE,
    QUOTED_MOD_RE,
    SENTENCE_SPLIT_RE,
    TRIVIAL_CMD_RE,
    _DOMAIN_BRIDGES,
    _GENERIC_ANCHOR_TOKENS,
    _STDLIB_OR_NOISE_PATHS,
    clean_markdown as _clean_markdown,
    decode_tool_arg as _decode_tool_arg,
    distill_fix_note as _distill_fix_note,
    domain_bridge_terms as _domain_bridge_terms,
    extract_command_line as _extract_command_line,
    extract_error_snippet as _extract_error_snippet,
    extract_file_anchor as _extract_file_anchor,
    extract_pitfall as _extract_pitfall,
    extract_pitfall_with_evidence as _extract_pitfall_with_evidence,
    extract_symptom_anchors as _extract_symptom_anchors,
    is_ephemeral_script_typo as _is_ephemeral_script_typo,
    is_real_failure as _is_real_failure,
    is_usable_file_anchor as _is_usable_file_anchor,
    iter_reply_sentences as _iter_reply_sentences,
    parse_evidence_anchors as _parse_evidence_anchors,
    score_and_distill_fix_note as _score_and_distill_fix_note,
    sentence_relevance as _sentence_relevance,
)
from memory_vault.store import (  # noqa: E402
    MemoryStore,
    _days_since,
    contains_secret,
    normalize_scope,
    resolve_git_root,
    utc_now_iso,
)

# Upper bound per Stop run (whole lines only); a turn cut by the cap is deferred to the next run.
MAX_TRANSCRIPT_BYTES_PER_RUN = 8 * 1024 * 1024
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

FORGET_PATTERNS = [
    re.compile(r"^(?:请)?(?:忘掉|忘记|删掉记忆|删除记忆|别再记(?:着|住)?)(?:关于)?[：:，,\s]*(.+)$"),
    re.compile(r"^(?:please\s+)?forget(?:\s+about|\s+that)?[:,\s]+(.+)$", re.IGNORECASE),
]

META_IGNORE_RE = re.compile(
    r"(?:记进记忆库|记忆库|记忆插件|列出.*记忆|memory_save|memory_list|memory_delete|memory_observe|memory_archive)",
    re.IGNORECASE,
)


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
        # Auto-captured titles are synthetic (`踩坑自动捕获: <raw error>`) and artificially
        # depress title_dice against human-curated Chinese titles; compare on body content.
        title="",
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


CD_TARGET_RE = re.compile(r"""(?:^|[;&|]\s*)cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))""")


def _infer_turn_scope(
    turn: List[Dict[str, Any]],
    base_scope: str,
    *,
    failed_cmd: str = "",
    file_anchor: str = "",
) -> str:
    """When the workspace is a non-Git parent folder containing multiple repos,
    infer the specific child Git repo touched by the failure or turn tool calls.
    """
    if not base_scope or base_scope == "global":
        return base_scope
    base_path = Path(base_scope).expanduser().resolve()
    if (base_path / ".git").exists():
        return base_scope

    def _child_git_repo(raw_path: str) -> Optional[str]:
        cleaned = (raw_path or "").strip().strip("'\"")
        if not cleaned or cleaned.startswith(("-", "$", "~", "http://", "https://", "<")):
            return None
        cand = Path(cleaned)
        if not cand.is_absolute():
            cand = base_path / cand
        try:
            cand = cand.resolve()
        except OSError:
            return None
        try:
            if os.path.commonpath([str(base_path), str(cand)]) != str(base_path):
                return None
        except ValueError:
            return None
        if cand == base_path:
            return None
        probe = cand
        while not probe.exists() and probe != base_path and probe.parent != probe:
            probe = probe.parent
        if probe == base_path:
            return None
        repo = resolve_git_root(probe)
        try:
            if repo != base_path and os.path.commonpath([str(base_path), str(repo)]) == str(base_path):
                if (repo / ".git").exists():
                    return str(repo)
        except ValueError:
            return None
        return None

    # 1. File anchor extracted directly from the error output or command.
    if file_anchor:
        hit = _child_git_repo(file_anchor)
        if hit:
            return hit

    # 2. `cd <dir>` targets inside the failing command.
    if failed_cmd:
        for m in CD_TARGET_RE.finditer(failed_cmd):
            target = m.group(1) or m.group(2) or m.group(3) or ""
            hit = _child_git_repo(target)
            if hit:
                return hit

    # 3. Tool-call paths and `cd` targets across the turn (only if unambiguous: exactly 1 child repo).
    touched_repos: List[str] = []
    for step in turn:
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in step.get("tool_calls") or []:
            name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            if name in ("edit_file", "write_file", "read_file"):
                raw_p = _decode_tool_arg(args.get("Path") or args.get("TargetFile"))
                hit = _child_git_repo(raw_p)
                if hit and hit not in touched_repos:
                    touched_repos.append(hit)
            elif name == "run_command":
                cmd = _decode_tool_arg(args.get("CommandLine"))
                for m in CD_TARGET_RE.finditer(cmd):
                    target = m.group(1) or m.group(2) or m.group(3) or ""
                    hit = _child_git_repo(target)
                    if hit and hit not in touched_repos:
                        touched_repos.append(hit)
    if len(touched_repos) == 1:
        return touched_repos[0]
    return base_scope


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
    reflect_cfg = reflect_config_from_env()

    for turn in turns:
        turn_max = max(int(e.get("step_index", -1)) for e in turn)
        if turn_max > max_step_idx:
            max_step_idx = turn_max
        if turn_max >= 0 and turn_max <= last_seen_step:
            continue

        if _turn_already_managed_memory(turn):
            continue

        pitfall_saved_this_turn = False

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
            ev_cmd, ev_file = _parse_evidence_anchors(evidence)
            pitfall_scope = _infer_turn_scope(turn, project_scope, failed_cmd=ev_cmd, file_anchor=ev_file)
            if _covered_by_existing(store, key, err_snippet, pitfall_scope, title=title, content=content):
                continue
            _, action = store.save(
                category="pitfall",
                key=key,
                title=title,
                content=content,
                evidence=evidence,
                scope=pitfall_scope,
                tags=["auto-captured"],
                importance=AUTO_PITFALL_IMPORTANCE,
                respect_tombstones=True,
                evidence_policy="reject",
            )
            if action in ("created", "updated", "merged"):
                counts["saved"] += 1
                pitfall_saved_this_turn = True

        # 3b. Opt-in async reflect extraction (disabled unless MEMORY_VAULT_REFLECT_PROVIDER is set)
        if reflect_cfg is not None and not pitfall_saved_this_turn:
            try:
                reflected = reflect_turn(turn, reflect_cfg)
                if reflected:
                    r_counts = apply_reflected_items(
                        store,
                        reflected,
                        scope=project_scope,
                        conversation_id=conv_id,
                        min_confidence=reflect_cfg.min_confidence,
                    )
                    counts["saved"] += r_counts["saved"]
                    counts["observed"] += r_counts["observed"]
                    counts["promoted"] += r_counts["promoted"]
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "reflect_turn_failed",
                    component="bg_collect",
                    level=logging.WARNING,
                    error=str(exc),
                )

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
