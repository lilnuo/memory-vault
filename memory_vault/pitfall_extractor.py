"""Pure pitfall extraction, error-symptom anchoring, and bilingual coherence gating."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from memory_vault.facets import assess_evidence
from memory_vault.tokenizer import contains_secret

AUTO_PITFALL_IMPORTANCE = 2  # below the SessionStart threshold (★3); recalled only on relevance

PITFALL_SIGNAL_RE = re.compile(
    r"(?:根因|原因|踩坑|避坑|冲突|权限|缺失|失败|报错|修复|解决|兼容|版本|"
    r"root cause|workaround|fixed|conflict|permission denied|not found|incompatible|enoent|eaddrinuse|"
    r"exec format|data race|import cycle|enospc|eperm|cmdlet|crlf)",
    re.IGNORECASE,
)

TRIVIAL_CMD_RE = re.compile(r"^\s*(?:ls|pwd|cat|head|tail|grep|rg|find|which|echo|true|false)\b")

# Commands whose exit code 1 means "no match / differs", not an error.
EXIT1_OK_CMD_RE = re.compile(r"(?:^|[;&|(]\s*)(?:diff|grep|egrep|fgrep|rg|cmp|test|\[)\s")

# Specific error signatures preferred over generic summary lines (e.g. Gradle's `FAILURE: Build failed`).
SPECIFIC_ERROR_LINE_RE = re.compile(
    r"(?:error\[E\d{4}\]|error\s+TS\d{4,5}\b|\bFATAL:|WARNING:\s*DATA RACE|"
    r"not recognized as the name of|import cycle not allowed|exec format error|"
    r"\b(?:EPERM|ENOSPC|EADDRINUSE|ENOENT|EACCES|ECONNREFUSED|ETIMEDOUT)\b|"
    r"\b(?:[A-Za-z_][\w.]*\.)?(?:[A-Za-z]+(?:Error|Exception)|AssertionError|KeyError|StopIteration)\s*:)",
    re.IGNORECASE,
)

# A line must look like a genuine error to be recorded as the symptom (no fallback to random output).
ERROR_LINE_RE = re.compile(
    r"(?:\berror\b|[A-Za-z]+(?:Error|Exception)\b|\bfatal\b|exception|traceback|denied|not found|no such file|\bcannot\b|can't|"
    r"address already in use|\bfailed\b|\bfailure\b|refused|timed out|\bunable to\b|"
    r"not recognized as|data race|import cycle|not allowed|exec format error|crashloopbackoff|imagepullbackoff|oomkilled|"
    r"\b(?:eperm|enospc|eacces|enoent|eaddrinuse|econnrefused|etimedout)\b|"
    r"报错|失败|错误|找不到|拒绝|无法)",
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
SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?])\s*|\n+")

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

FILE_ANCHOR_RE = re.compile(
    r'(?:File\s+"([^"]+)"|(?<![A-Za-z0-9_/.])((?:(?:/|\./|\.\./)?(?:[\w.\-]+/)*)[\w\-]+\.(?:py|ts|tsx|js|jsx|mjs|json|ya?ml|toml|sh|sql|css|html|go|rs|java))\b)'
)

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
    (
        re.compile(r"not recognized as the name of a cmdlet", re.IGNORECASE),
        ("powershell", "cmdlet", "select-string", "未安装", "找不到命令", "path"),
    ),
    (
        re.compile(r"(?:\\r|\bcrlf\b|bad interpreter)", re.IGNORECASE),
        ("crlf", "shebang", "dos2unix", "line endings", "换行符", "lf"),
    ),
    (
        re.compile(r"error\[e\d{4}\]", re.IGNORECASE),
        ("rust", "cargo", "borrow", "moved", "clone", "crate", "dev-dependencies", "cargo.toml", "借用", "移动"),
    ),
    (
        re.compile(r"(?:\bdata race\b|\bimport cycle\b)", re.IGNORECASE),
        ("race", "mutex", "rwmutex", "concurrent", "circular", "import", "package", "shared", "竞态", "循环依赖"),
    ),
    (
        re.compile(r"(?:unsupportedclassversionerror|nullpointerexception|classnotfoundexception|class file version)", re.IGNORECASE),
        ("java", "jdk", "java_home", "bytecode", "null", "maven", "gradle", "版本"),
    ),
    (
        re.compile(r"(?:error\s+ts\d{4,5}\b|\benospc\b|file watchers)", re.IGNORECASE),
        ("tsconfig", "paths", "alias", "inotify", "watcher", "watchers", "max_user_watches", "enospc"),
    ),
    (
        re.compile(r"(?:exec format error|crashloopbackoff|imagepullbackoff)", re.IGNORECASE),
        ("docker", "platform", "amd64", "arm64", "arch", "架构", "镜像", "buildx"),
    ),
    (
        re.compile(r"fatal:.*(?:role|database).*does not exist", re.IGNORECASE),
        ("postgres", "postgresql", "psql", "role", "createuser", "database", "用户", "库不存在"),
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


def extract_error_snippet(content: str) -> str:
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith(NOISE_LINE_PREFIXES)]
    # Python tracebacks: the informative line is the final `SomeError: message`, not the header.
    if any(ln.startswith("Traceback (most recent call last)") for ln in lines):
        for ln in reversed(lines):
            if EXC_LINE_RE.match(ln):
                return ln[:180]
    for ln in lines:
        if ln.startswith("Traceback (most recent call last)") or ln.startswith('File "'):
            continue
        if SPECIFIC_ERROR_LINE_RE.search(ln):
            return ln[:180]
    for ln in lines:
        if ln.startswith("Traceback (most recent call last)") or ln.startswith('File "'):
            continue
        if ERROR_LINE_RE.search(ln):
            return ln[:180]
    return ""


def extract_command_line(content: str) -> str:
    m = re.search(r"(?:CommandLine|Command):\s*(.+)", content or "")
    return m.group(1).strip()[:120] if m else ""


def decode_tool_arg(value: Any) -> str:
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


def clean_markdown(text: str) -> str:
    text = MD_LINK_RE.sub(r"\1", text or "")
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def is_ephemeral_script_typo(cmd: str, err_snippet: str, output: str = "") -> bool:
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


def extract_symptom_anchors(err_snippet: str, failed_cmd: str = "") -> Tuple[List[str], List[str]]:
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
    err_low = err.lower()
    for phrase in (
        "eaddrinuse", "enoent", "eacces", "econnrefused", "etimedout",
        "eperm", "enospc", "data race", "import cycle", "exec format error",
        "crashloopbackoff", "oomkilled", "not recognized", "file watchers",
        "x509", "permission denied", "database is locked", "sqlite3",
    ):
        if phrase in err_low:
            _add(exact, phrase)

    # Rust (E0382) & TypeScript (TS2307) diagnostic codes
    for m in re.finditer(r"\b((?:E\d{4}|TS\d{4,5}))\b", err):
        _add(exact, m.group(1))

    # Backticked identifiers (e.g. Rust `cfg`, `tokio`)
    for m in re.finditer(r"`([A-Za-z_][A-Za-z0-9_.\-/]{1,40})`", err):
        _add(exact, m.group(1))

    # PowerShell missing term (`The term 'grep' is not recognized`)
    m_ps = re.search(r"The term\s+'([^']+)'\s+is not recognized", err, re.IGNORECASE)
    if m_ps:
        _add(exact, m_ps.group(1))

    # Named entity after role/database/table/crate/module/package/imports
    for m in re.finditer(r"\b(?:role|database|table|crate|module|package|imports)\s+['\"`]?([@A-Za-z0-9_.\-/]+)['\"`]?", err, re.IGNORECASE):
        _add(exact, m.group(1))

    # Java / exception class names & `because <sym> is null`
    for m in re.finditer(r"\b([A-Z][A-Za-z0-9]*(?:Error|Exception))\b", err):
        _add(exact, m.group(1))
    m_null = re.search(r"\bbecause\s+([A-Za-z_]\w*)\s+is\s+null\b", err, re.IGNORECASE)
    if m_null:
        _add(exact, m_null.group(1))

    # Escaped \r in CRLF shebang errors (e.g. `'bash\r'`)
    if "\\r" in err or "crlf" in err_low:
        _add(exact, "crlf")
        if "bash" in err_low:
            _add(exact, "bash")

    for m in re.finditer(r"\b([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)\b", err):
        host_or_file = m.group(1).lower()
        if not host_or_file.startswith(("traceback", "file")):
            _add(exact, host_or_file)

    # 5. Quoted symbol/value names inside AssertionError / KeyError / etc.
    if re.search(r"\b(?:AssertionError|KeyError|AttributeError|ValueError)\b", err):
        for m in re.finditer(r"['\"]([A-Za-z_][A-Za-z0-9_.\-]{2,})['\"]", err):
            _add(exact, m.group(1))

    return exact, substr


def domain_bridge_terms(err_snippet: str, failed_cmd: str = "") -> List[str]:
    """Return bilingual domain terms corresponding to the error class (empty for generic syntax/assertion errors)."""
    probe = f"{err_snippet or ''}\n{failed_cmd or ''}"
    terms: List[str] = []
    for pat, vocab in _DOMAIN_BRIDGES:
        if pat.search(probe):
            for term in vocab:
                if term not in terms:
                    terms.append(term)
    return terms


def sentence_relevance(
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


def iter_reply_sentences(final_reply: str) -> List[str]:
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
            s = clean_markdown(sent)
            if len(s) >= 8:
                sentences.append(s)
    return sentences


def score_and_distill_fix_note(
    final_reply: str,
    *,
    err_snippet: str = "",
    failed_cmd: str = "",
) -> Tuple[int, str]:
    """Distill cause/fix sentences from `final_reply` that are coherent with `(err_snippet, failed_cmd)`.

    When `err_snippet` and `failed_cmd` are omitted, falls back to unscoped cause/fix extraction
    for backwards compatibility.
    """
    sentences = iter_reply_sentences(final_reply)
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

    exact_anchors, substr_anchors = extract_symptom_anchors(err_snippet, failed_cmd)
    bridge_terms = domain_bridge_terms(err_snippet, failed_cmd)

    scored: List[Tuple[int, int, str]] = []  # (score, original_idx, sentence)
    for idx, s in enumerate(sentences):
        if not CAUSE_FIX_RE.search(s):
            continue
        direct, bridge = sentence_relevance(s, exact_anchors, substr_anchors, bridge_terms)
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


def distill_fix_note(final_reply: str, *, err_snippet: str = "", failed_cmd: str = "") -> str:
    """Keep only reply sentences that state a cause or a fix (never unrelated summary bullets)."""
    _, note = score_and_distill_fix_note(final_reply, err_snippet=err_snippet, failed_cmd=failed_cmd)
    return note


def is_real_failure(code: Any, cmd: str, output: str = "") -> bool:
    if not isinstance(code, int) or code == 0:
        return False
    if output and re.search(r"(?:command not found|not recognized as)", output, re.IGNORECASE):
        return True
    if cmd and TRIVIAL_CMD_RE.match(cmd):
        return False
    if code == 1 and cmd and EXIT1_OK_CMD_RE.search(cmd):
        return False
    return True


def is_usable_file_anchor(candidate: str) -> bool:
    c = (candidate or "").strip()
    if not c or c.startswith(("http://", "https://", "<")):
        return False
    low = c.lower()
    if any(noise in low for noise in _STDLIB_OR_NOISE_PATHS):
        return False
    return True


def extract_file_anchor(cmd: str, output: str) -> str:
    for text in (output or "", cmd or ""):
        for m in FILE_ANCHOR_RE.finditer(text):
            candidate = (m.group(1) or m.group(2) or "").strip()
            if is_usable_file_anchor(candidate):
                return candidate[:100]
    return ""


def parse_evidence_anchors(evidence: str) -> Tuple[str, str]:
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


def extract_pitfall_with_evidence(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str, str, str]]:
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
            if tc is not None and str(tc.get("name") or "") in ("run_command", "Bash"):
                args = tc.get("args") or {}
                cmd = decode_tool_arg(args.get("CommandLine") or args.get("command"))
            else:
                cmd = extract_command_line(content)
            if is_real_failure(code, cmd, content):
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
        err_snippet = extract_error_snippet(out)
        if not err_snippet:
            continue
        if contains_secret(err_snippet) or contains_secret(cmd):
            continue
        if is_ephemeral_script_typo(cmd, err_snippet, out):
            continue
        score, fix_note = score_and_distill_fix_note(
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
    file_anchor = extract_file_anchor(failed_cmd, failed_output)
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


def extract_pitfall(turn_steps: List[Dict[str, Any]]) -> Optional[Tuple[str, str, str, str]]:
    """Return (key, title, content, error_snippet) for a failure -> recovery -> explained-fix turn."""
    res = extract_pitfall_with_evidence(turn_steps)
    if res is None:
        return None
    return res[0], res[1], res[2], res[3]
