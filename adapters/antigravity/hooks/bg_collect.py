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
    r"address already in use|\bfailed\b|\bfailure\b|refused|timed out|\bunable to\b|报错|失败|错误|找不到|拒绝|无法)",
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

# Ad-hoc inline scripts (python -c, heredocs, node -e, etc.) whose syntax/name typos are
# ephemeral agent typing errors with zero cross-session reuse value.
INLINE_SCRIPT_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python3?(?:\.\d+)?\s+(?:-c\b|-\s*<<)|(?:node|deno|bun)\s+(?:-e|--eval)\b|(?:ruby|perl)\s+-e\b)",
    re.IGNORECASE,
)
EPHEMERAL_TYPO_ERR_RE = re.compile(
    r"\b(?:SyntaxError|IndentationError|TabError|NameError|UnboundLocalError)\b"
)
QUOTED_MOD_RE = re.compile(r"(?:No module named|Cannot find module)\s+['\"]([^'\"]+)['\"]", re.IGNORECASE)
CMD_NOT_FOUND_RE = re.compile(r"command not found:\s*([A-Za-z0-9_.\-]+)", re.IGNORECASE)
PORT_OR_ERRNO_RE = re.compile(r"(?:::|port\s+|:\s*|code\s*[:=]?\s*|failed to get:\s*-?|\b)(\d{3,5})\b", re.IGNORECASE)
LINE_NUM_RE = re.compile(r"\bline\s+(\d+)\b", re.IGNORECASE)

_GENERIC_ANCHOR_TOKENS = {
    "error", "errors", "exception", "fatal", "failed", "failure", "warning", "traceback",
    "file", "line", "module", "named", "command", "not", "found", "such", "from", "import",
    "code", "exit", "status", "return", "returned", "daemon", "response", "available",
    "already", "use", "using", "listen", "address", "unexpected", "character", "after",
    "continuation", "invalid", "syntax", "defined", "did", "you", "forget", "most", "recent",
    "call", "last", "the", "and", "for", "with", "that", "this", "are", "was", "were",
    "cannot", "unable", "could", "would", "should", "refused", "denied", "missing",
    "python", "python3", "bash", "zsh", "sh", "env", "cd", "ls", "mkdir", "cp", "rm",
    "cat", "echo", "true", "false", "usr", "bin", "local", "users", "desktop", "tmp",
    "var", "etc", "home", "src", "lib", "test", "tests", "scripts", "unittest", "discover",
    "run", "dev", "build", "check", "start", "exec", "string", "stdin", "stdout", "stderr",
}

# Bilingual error-class -> domain vocabulary bridges so an English CLI error can match a
# genuine Chinese root-cause explanation without accepting unrelated summary bullets.
_DOMAIN_BRIDGES: List[Tuple[re.Pattern[str], Tuple[str, ...]]] = [
    (
        re.compile(r"(?:eaddrinuse|address already in use|ports? are not available|port\s+\d+.*in use)", re.IGNORECASE),
        ("端口", "占用", "映射", "监听", "port", "bind", "listen"),
    ),
    (
        re.compile(r"(?:modulenotfounderror|importerror|no module named|cannot find module)", re.IGNORECASE),
        (
            "未安装", "没装", "缺少依赖", "缺少模块", "找不到模块", "第三方依赖", "依赖包",
            "模块路径", "pythonpath", "editable", "venv", "virtualenv", "site-packages",
            "pip", "uv", "pyyaml", "sys.path", "绕过.*依赖",
        ),
    ),
    (
        re.compile(r"(?:command not found|not recognized as an internal)", re.IGNORECASE),
        ("未安装", "找不到命令", "环境变量", "path", "可执行文件"),
    ),
    (
        re.compile(r"(?:permission denied|eacces|operation not permitted)", re.IGNORECASE),
        ("权限", "chmod", "可执行位", "可执行权限", "sudo", "拒绝访问", "permission"),
    ),
    (
        re.compile(r"(?:\btls\b|\bx509\b|certificate|\bssl\b|econnrefused|timed out)", re.IGNORECASE),
        ("证书", "代理", "信任链", "tls", "ssl", "x509", "cert", "proxy", "超时", "断连"),
    ),
    (
        re.compile(r"(?:failed to get:\s*-?\d+|publickey|keychain|authentication|passphrase|\berror:\s*40[13]\b)", re.IGNORECASE),
        ("钥匙串", "凭据", "口令", "ssh", "https", "remote", "token", "鉴权", "认证", "公钥", "私钥", "passphrase", "keychain"),
    ),
    (
        re.compile(r"(?:sqlite3|database is locked|operationalerror|integrityerror)", re.IGNORECASE),
        ("sqlite", "wal", "busy_timeout", "锁库", "数据库锁", "并发写", "pragma", "外键"),
    ),
]

_STDLIB_OR_NOISE_PATHS = (
    "/library/frameworks/python.framework/",
    "/system/library/",
    "/usr/lib/python",
    "/usr/local/lib/python",
    "site-packages/",
    "dist-packages/",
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
    """Transcript tool-call args are JSON-encoded strings (e.g. '"ls -la"').

    Truncated transcript fields may cut off the closing quote, leaving a raw
    string that starts with `"` and contains escaped `\\n`/`\\"` sequences.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except (ValueError, TypeError):
            pass
        if value.startswith('"'):
            inner = value[1:-1] if (len(value) >= 2 and value.endswith('"')) else value[1:]
            inner = (
                inner.replace("\\n", "\n")
                .replace("\\r", "\r")
                .replace("\\t", "\t")
                .replace('\\"', '"')
                .replace("\\\\", "\\")
            )
            return inner
        return value
    return "" if value is None else str(value)


def _clean_markdown(text: str) -> str:
    text = MD_LINK_RE.sub(r"\1", text or "")
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _is_ephemeral_script_typo(cmd: str, err_snippet: str, output: str = "") -> bool:
    """Filter throwaway syntax/name typos inside ad-hoc inline one-liners (`python -c`, heredocs, `node -e`)."""
    if not EPHEMERAL_TYPO_ERR_RE.search(err_snippet or ""):
        return False
    if INLINE_SCRIPT_RE.search(cmd or ""):
        return True
    if 'File "<string>"' in (output or "") or 'File "<stdin>"' in (output or ""):
        return True
    return False


def _match_term(term: str, text_lower: str, *, allow_substring: bool = False) -> bool:
    if not term:
        return False
    if term.isascii():
        if allow_substring and len(term) >= 4 and term.isalpha():
            return term in text_lower
        if term.isdigit():
            return bool(re.search(rf"(?<!\d){re.escape(term)}(?!\d)", text_lower))
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", text_lower))
    if ".*" in term:
        return bool(re.search(term, text_lower))
    return term in text_lower


def _extract_symptom_anchors(err_snippet: str, failed_cmd: str = "") -> Tuple[List[str], List[str]]:
    """Extract (exact_anchors, substring_anchors) strictly from the error symptom."""
    err = err_snippet or ""
    exact: List[str] = []
    substr: List[str] = []

    def _add(target: List[str], tok: str) -> None:
        t = tok.strip().lower().strip("'\"`.,:;()[]")
        if len(t) < 2 or t in _GENERIC_ANCHOR_TOKENS:
            return
        if t not in target:
            target.append(t)

    # 1. Quoted missing module/package names: e.g. No module named 'yaml' or 'my_pkg.core'
    for m in QUOTED_MOD_RE.finditer(err):
        mod = m.group(1).strip()
        for part in [mod] + mod.split("."):
            clean = part.strip().lower()
            if len(clean) >= 4 and clean.isalpha():
                _add(substr, clean)
            else:
                _add(exact, clean)

    # 2. Missing executable after `command not found: <cmd>`
    m_cmd = CMD_NOT_FOUND_RE.search(err)
    if m_cmd:
        _add(exact, m_cmd.group(1))

    # 3. Specific ports or numeric error codes (excluding `line N` numbers)
    line_nums = set(LINE_NUM_RE.findall(err))
    for m in PORT_OR_ERRNO_RE.finditer(err):
        num = m.group(1)
        if num not in line_nums:
            _add(exact, num)

    # 4. Specific error codes / phrases / hostnames / basenames inside err_snippet
    for phrase in (
        "eaddrinuse", "enoent", "eacces", "econnrefused", "etimedout",
        "x509", "permission denied", "database is locked", "sqlite3",
    ):
        if phrase in err.lower():
            _add(exact, phrase)

    for m in re.finditer(r"\b([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)\b", err):
        host_or_file = m.group(1).lower()
        if not host_or_file.startswith(("traceback", "file")):
            _add(exact, host_or_file)

    # 5. Quoted symbol/value names inside AssertionError / KeyError / etc.
    if re.search(r"\b(?:AssertionError|KeyError|AttributeError|ValueError)\b", err):
        for m in re.finditer(r"['\"]([A-Za-z_][A-Za-z0-9_.\-]{2,})['\"]", err):
            _add(exact, m.group(1))

    return exact, substr


def _domain_bridge_terms(err_snippet: str, failed_cmd: str = "") -> List[str]:
    """Return bilingual domain terms corresponding to the error class (empty for generic syntax/assertion errors)."""
    probe = f"{err_snippet or ''}\n{failed_cmd or ''}"
    terms: List[str] = []
    for pat, vocab in _DOMAIN_BRIDGES:
        if pat.search(probe):
            for term in vocab:
                if term not in terms:
                    terms.append(term)
    return terms


def _sentence_relevance(
    sentence: str,
    exact_anchors: List[str],
    substr_anchors: List[str],
    bridge_terms: List[str],
) -> Tuple[int, int]:
    """Return (direct_hits, bridge_hits) measuring whether `sentence` actually explains the symptom."""
    low = (sentence or "").lower()
    direct = 0
    for tok in exact_anchors:
        if _match_term(tok, low, allow_substring=False):
            direct += 1
    for tok in substr_anchors:
        if _match_term(tok, low, allow_substring=True):
            direct += 1
    bridge = 0
    for term in bridge_terms:
        if _match_term(term, low, allow_substring=False):
            bridge += 1
    return direct, bridge


def _iter_reply_sentences(final_reply: str) -> List[str]:
    sentences: List[str] = []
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
            if len(s) >= 8:
                sentences.append(s)
    return sentences


def _score_and_distill_fix_note(
    final_reply: str,
    *,
    err_snippet: str = "",
    failed_cmd: str = "",
) -> Tuple[int, str]:
    """Distill cause/fix sentences from `final_reply` that are coherent with `(err_snippet, failed_cmd)`.

    When `err_snippet` and `failed_cmd` are omitted, falls back to unscoped cause/fix extraction
    for backwards compatibility.
    """
    sentences = _iter_reply_sentences(final_reply)
    if not sentences:
        return 0, ""

    if not err_snippet and not failed_cmd:
        picked: List[str] = []
        for s in sentences:
            if not CAUSE_FIX_RE.search(s):
                continue
            if s not in picked:
                picked.append(s)
            if len(picked) >= 2:
                break
        return (1 if picked else 0), " ".join(picked)[:260]

    exact_anchors, substr_anchors = _extract_symptom_anchors(err_snippet, failed_cmd)
    bridge_terms = _domain_bridge_terms(err_snippet, failed_cmd)

    scored: List[Tuple[int, int, str]] = []  # (score, original_idx, sentence)
    for idx, s in enumerate(sentences):
        if not CAUSE_FIX_RE.search(s):
            continue
        direct, bridge = _sentence_relevance(s, exact_anchors, substr_anchors, bridge_terms)
        if direct >= 1 or bridge >= 2:
            score = direct * 3 + bridge
            scored.append((score, idx, s))

    if not scored:
        return 0, ""

    # Pick up to 2 highest-scoring relevant sentences, preserving their original reply order.
    top = sorted(scored, key=lambda item: (-item[0], item[1]))[:2]
    top.sort(key=lambda item: item[1])
    best_score = sum(item[0] for item in top)
    picked_unique: List[str] = []
    for _, _, s in top:
        if s not in picked_unique:
            picked_unique.append(s)
    return best_score, " ".join(picked_unique)[:260]


def _distill_fix_note(final_reply: str, *, err_snippet: str = "", failed_cmd: str = "") -> str:
    """Keep only reply sentences that state a cause or a fix (never unrelated summary bullets)."""
    _, note = _score_and_distill_fix_note(final_reply, err_snippet=err_snippet, failed_cmd=failed_cmd)
    return note


def _is_real_failure(code: Any, cmd: str) -> bool:
    if not isinstance(code, int) or code == 0:
        return False
    if cmd and TRIVIAL_CMD_RE.match(cmd):
        return False
    if code == 1 and cmd and EXIT1_OK_CMD_RE.search(cmd):
        return False
    return True


FILE_ANCHOR_RE = re.compile(
    r'(?:File\s+"([^"]+)"|(?<![A-Za-z0-9_/.])((?:(?:/|\./|\.\./)?(?:[\w.\-]+/)*)[\w\-]+\.(?:py|ts|tsx|js|jsx|mjs|json|ya?ml|toml|sh|sql|css|html|go|rs|java))\b)'
)


def _is_usable_file_anchor(candidate: str) -> bool:
    c = (candidate or "").strip()
    if not c or c.startswith(("http://", "https://", "<")):
        return False
    low = c.lower()
    if any(noise in low for noise in _STDLIB_OR_NOISE_PATHS):
        return False
    return True


def _extract_file_anchor(cmd: str, output: str) -> str:
    for text in (output or "", cmd or ""):
        for m in FILE_ANCHOR_RE.finditer(text):
            candidate = (m.group(1) or m.group(2) or "").strip()
            if _is_usable_file_anchor(candidate):
                return candidate[:100]
    return ""


def _extract_pitfall_with_evidence(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str, str, str]]:
    """Return (key, title, content, error_snippet, evidence) for a failure -> recovery -> explained-fix turn."""
    failed_steps: List[Tuple[str, Dict[str, Any]]] = []
    recovered = False
    final_reply = ""
    # Track tool calls per PLANNER_RESPONSE batch so backgrounded (RUNNING) or INVALID tool
    # steps consume their own slot instead of permanently shifting later run_command bindings.
    batch_tool_calls: List[Dict[str, Any]] = []

    for step in turn_steps:
        stype = step.get("type")
        if stype == "PLANNER_RESPONSE":
            tcs = step.get("tool_calls") or []
            if tcs:
                batch_tool_calls = list(tcs)
            if step.get("content"):
                final_reply = str(step.get("content"))
        elif stype == "GENERIC":
            tc = batch_tool_calls.pop(0) if batch_tool_calls else None
            if "exit_code" not in step:
                continue
            code = step.get("exit_code")
            content = str(step.get("content") or "")
            if tc is not None and str(tc.get("name") or "") == "run_command":
                cmd = _decode_tool_arg((tc.get("args") or {}).get("CommandLine"))
            else:
                cmd = _extract_command_line(content)
            if _is_real_failure(code, cmd):
                failed_steps.append((cmd, step))
            elif code == 0 and failed_steps:
                recovered = True

    if not failed_steps or not recovered or not final_reply:
        return None
    if not PITFALL_SIGNAL_RE.search(final_reply):
        return None
    if contains_secret(final_reply):
        return None

    # Evaluate every failed step and pair each only with sentences in `final_reply` that
    # genuinely explain THAT failure; pick the highest-scoring coherent match.
    best_candidate: Optional[Tuple[int, str, str, str, str]] = None  # (score, cmd, out, err, fix_note)
    for cmd, err_step in failed_steps:
        out = str(err_step.get("content") or "")
        err_snippet = _extract_error_snippet(out)
        if not err_snippet:
            continue
        if contains_secret(err_snippet) or contains_secret(cmd):
            continue
        if _is_ephemeral_script_typo(cmd, err_snippet, out):
            continue
        score, fix_note = _score_and_distill_fix_note(
            final_reply, err_snippet=err_snippet, failed_cmd=cmd
        )
        if not fix_note or score <= 0:
            continue
        if best_candidate is None or score > best_candidate[0]:
            best_candidate = (score, cmd, out, err_snippet, fix_note)

    if best_candidate is None:
        return None

    _, failed_cmd, failed_output, err_snippet, fix_note = best_candidate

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


def _parse_evidence_anchors(evidence: str) -> Tuple[str, str]:
    """Extract (failed_cmd, file_anchor) stored in `cmd: ... | file: ... | err: ...`."""
    failed_cmd = ""
    file_anchor = ""
    for part in (evidence or "").split(" | "):
        stripped = part.strip()
        if stripped.startswith("cmd:") and not failed_cmd:
            failed_cmd = stripped[4:].strip()
        elif stripped.startswith("file:") and not file_anchor:
            file_anchor = stripped[5:].strip()
    return failed_cmd, file_anchor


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
