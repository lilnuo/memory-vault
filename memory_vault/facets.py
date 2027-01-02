from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Set, Tuple

# Qualifiers indicating a temporary, one-off instruction rather than a standing preference.
TEMPORARY_QUALIFIER_RE = re.compile(
    r"(?:这次|这回|今天先|暂时|临时|先别|先不用|先跳过|就这一次|仅本次|姑且|"
    r"\b(?:this time|for now|temporarily|just once|only today|skip for now)\b)",
    re.IGNORECASE,
)

# Concrete evidence anchor patterns used to verify pitfall & decision writes.
COMMAND_ANCHOR_RE = re.compile(
    r"(?:`[^`]{2,120}`|"
    r"\b(?:cmd|command)\s*[:=]\s*\S+|"
    r"(?:^|[\s(`'\"])(?:\./|~/|/\w+/)[\w.\-/]+|"
    r"\b(?:git|python3?|pip3?|uv|pnpm|npm|yarn|npx|node|docker|pytest|ruff|make|curl|ssh|chmod|systemctl|brew|cargo|go|rustc|sqlite3|mvn|gradlew|psql|tsc|dotnet|powershell|pwsh|dos2unix|sysctl|createuser|taskkill)\s+[A-Za-z0-9_.\-/]+)",
    re.IGNORECASE,
)
PATH_OR_SYMBOL_ANCHOR_RE = re.compile(
    r"(?:\b[\w.\-]+/[\w.\-/]+|"
    r"\b[\w\-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|json|ya?ml|toml|md|sh|sql|css|html|conf|cfg|ini|env|lock|go|rs|java)\b|"
    r"\b(?:PRAGMA|WAL|FTS5|SQLite|UTF-8|SHA-256|CORS|HTTP\s*[1-5]\d{2}|OOM|HMR|ESM|TLS|SSH|PAT|UTC|dvh)\b|"
    r"\b[a-z_][a-z0-9_]*\(\)|"
    r"\b(?:line\s+\d+|:\d{2,5})\b)",
    re.IGNORECASE,
)
ERROR_ANCHOR_RE = re.compile(
    r"(?:\b(?:[A-Za-z]+(?:Error|Exception)|EADDRINUSE|ENOENT|EACCES|EPERM|ENOSPC|ECONNREFUSED|ETIMEDOUT|SIGTERM|SIGKILL|SEGFAULT|E\d{4}|TS\d{4,5})\b|"
    r"\b(?:fatal|traceback|permission denied|command not found|not recognized|no such file|address already in use|data race|import cycle|exec format error|not trusted|exit\s*code\s*\d+|errno\s*-?\d+)\b|"
    r"(?:^|\s)-\d{4,6}\b|"
    r"(?:端口冲突|端口被.*占|证书校验失败|权限不足|无可执行|未匹配通配符|找不到模块|外键约束|时区默认|内存暴涨|断连|报错|失败))",
    re.IGNORECASE,
)
PITFALL_CAUSE_FIX_RE = re.compile(
    r"(?:现象|根因|原因|是因为|由于|导致|避坑|解决|修复|绕过|规避|改为|改用|改成|换成|升级|开启|关闭|显式|配置|"
    r"\b(?:symptom|root cause|caused by|because|workaround|solution|fix(?:ed)?\s+by|instead of|set\s+\w+|enable\s+\w+)\b)",
    re.IGNORECASE,
)
DECISION_RATIONALE_RE = re.compile(
    r"(?:因为|由于|为了|避免|防止|采用|选用|统一|约定|权衡|替代|架构|设计|优先|默认|保持|兼容|隔离|解耦|原子|"
    r"\b(?:because|rationale|trade[- ]?off|to prevent|to avoid|instead of|chosen|adopted|decided|architecture|design|isolation|atomic)\b)",
    re.IGNORECASE,
)

# Lightweight token/bigram extractor for local free-text similarity (zero external deps).
_SIM_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_SIM_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/]+|[\u4e00-\u9fff\u3400-\u4dbf]+")
_SIM_SUBTOKEN_RE = re.compile(r"[_\-./]+")
_SIM_STOPWORDS: Set[str] = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of",
    "in", "on", "at", "for", "with", "and", "or", "not", "this", "that",
    "it", "we", "you", "my", "your", "do", "does", "did", "can", "could",
    "would", "should", "will", "just", "very", "more", "some", "any", "all",
    "please", "use", "using", "prefer", "always", "never", "default",
    "的", "了", "是", "在", "我", "你", "他", "她", "它", "们", "吗", "呢",
    "吧", "啊", "哦", "嗯", "这", "那", "个", "一", "有", "和", "与", "或",
    "就", "都", "也", "还", "很", "太", "以后", "平时", "默认", "一律",
    "统一", "习惯", "偏好", "喜欢", "不要", "别再", "尽量", "观察", "潜在",
    "用户", "现象", "根因", "避坑", "处理", "解决", "问题", "时候", "东西",
    "一个", "这个", "那个", "需要", "应该", "可以", "进行", "通过", "使用",
}
_SIM_GENERIC: Set[str] = {
    "code", "file", "files", "project", "repo", "error", "errors", "bug", "fix",
    "test", "tests", "config", "data", "tool", "tools", "system", "app", "run",
    "代码", "文件", "项目", "仓库", "系统", "工具", "数据", "功能", "配置",
    "环境", "测试", "日志", "脚本", "报错", "错误", "失败", "修复", "自动",
    "手动", "本地", "后台", "记忆", "踩坑", "规则",
}

# Explicit remember directives that bypass the multi-session observation threshold.
EXPLICIT_REMEMBER_PATTERNS = [
    re.compile(r"^(?:请)?(?:记住|记一下|帮我记(?:着|住)?)(?:一下)?[：:，,\s]*(.+)$"),
    re.compile(r"^(?:以后|往后|从现在起)(?:一律|必须|务必|永远)[：:，,\s]*(.+)$"),
    re.compile(r"^(?:please\s+)?(?:always\s+)?remember(?:\s+that)?[:,\s]+(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?always\s+(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?(never\s+.+)$", re.IGNORECASE),
]

# Canonical developer preference facets so paraphrases across distinct dialogs converge.
# Tuple format: (facet_key, canonical_title, canonical_summary, tags, regex)
CANONICAL_FACETS: List[Tuple[str, str, str, List[str], re.Pattern[str]]] = [
    (
        "pref.style.concise",
        "回答保持简洁直给",
        "用户偏好精简直接的表达，先给结论和核心干货，避免冗长客套与废话。",
        ["style", "concise"],
        re.compile(r"(?:(?<!过于)(?<!太)(?<!不要)(?<!别)(?:精简|简洁|简短)|别废话|少废话|长话短说|直接给结论|别长篇大论|言简意赅|\b(?:concise|brief|tl;dr|keep it short|shorter)\b)", re.IGNORECASE),
    ),
    (
        "pref.style.chinese_comments",
        "代码注释优先使用中文",
        "用户偏好在代码注释与说明中使用中文，便于快速阅读与协作。",
        ["style", "chinese", "comments"],
        re.compile(r"(?:注释用中文|中文注释|写中文注释|\bchinese comments\b)", re.IGNORECASE),
    ),
    (
        "pref.code.zero_deps",
        "小工具优先零外部依赖（纯标准库）",
        "用户偏好脚本与轻量工具尽量使用语言标准库、减少第三方依赖与环境折腾。",
        ["architecture", "zero-deps"],
        re.compile(r"(?:零依赖|无依赖|别装第三方|不用第三方|纯标准库|标准库实现|\b(?:zero[- ]dep|no external dep|stdlib only)\b)", re.IGNORECASE),
    ),
    (
        "pref.code.no_unrelated_edits",
        "不顺手修改无关文件或代码",
        "修改代码时严格收敛在当前任务范围内，不要顺手重构或格式化无关文件。",
        ["guardrail", "git-diff"],
        re.compile(r"(?:别顺手改|不要顺手|别动无关|不要改无关|只改相关|\b(?:don't touch unrelated|avoid unrelated changes)\b)", re.IGNORECASE),
    ),
    (
        "pref.tool.pnpm",
        "前端项目优先使用 pnpm",
        "Node / 前端项目默认使用 pnpm 管理依赖，避免混用 npm 或 yarn lockfile。",
        ["node", "pnpm"],
        re.compile(r"(?:(?:用|换|切|优先|默认|统一|习惯)\s*pnpm|别用\s*(?:npm|yarn).{0,12}pnpm|\b(?:use|prefer)\s+pnpm\b)", re.IGNORECASE),
    ),
    (
        "pref.tool.uv",
        "Python 环境与依赖优先使用 uv",
        "Python 项目优先使用 uv 管理虚拟环境与依赖。",
        ["python", "uv"],
        re.compile(r"(?:(?:用|换|优先|默认|统一|习惯)\s*uv\b|\b(?:use|prefer)\s+uv\b)", re.IGNORECASE),
    ),
    (
        "pref.tool.ruff",
        "Python 代码统一使用 ruff 检查与格式化",
        "Python 代码 lint 与格式化统一使用 ruff。",
        ["python", "ruff"],
        re.compile(r"(?:(?:用|换|优先|默认|统一|习惯)\s*ruff\b|\b(?:use|prefer)\s+ruff\b)", re.IGNORECASE),
    ),
    (
        "pref.tool.vitest",
        "前端单测优先使用 vitest",
        "前端/TypeScript 项目测试框架默认使用 vitest。",
        ["testing", "vitest"],
        re.compile(r"(?:(?:用|换|优先|默认|统一|习惯)\s*vitest\b|\b(?:use|prefer)\s+vitest\b)", re.IGNORECASE),
    ),
    (
        "pref.tool.pytest",
        "Python 单测优先使用 pytest",
        "Python 项目单元测试优先使用 pytest。",
        ["python", "pytest"],
        re.compile(r"(?:(?:用|换|优先|默认|统一|习惯)\s*pytest\b|\b(?:use|prefer)\s+pytest\b)", re.IGNORECASE),
    ),
    (
        "pref.workflow.plan_first",
        "复杂改动前先给方案再动手",
        "做复杂架构变更或批量修改前，先简明对齐方案，确认后再落代码。",
        ["workflow", "planning"],
        re.compile(r"(?:先给方案|先对齐方案|先别急着写|先讨论方案|先出方案|\b(?:plan first|propose a plan before)\b)", re.IGNORECASE),
    ),
    (
        "pref.workflow.data_benchmark",
        "迭代优化注重版本对比与量化数据验证",
        "进行多版本迭代时，偏好保留版本差异说明并用控制变量数据比对验证改动效果。",
        ["workflow", "benchmark"],
        re.compile(r"(?:数据比对|控制变量|版本对比|量化对比|基准测试|\b(?:benchmark|ablation|controlled comparison)\b)", re.IGNORECASE),
    ),
]

# Soft recurring preference indicators (routed to observation pool, never single-turn formal save).
IMPLICIT_PREF_RE = re.compile(
    r"(?:(?<!读完)(?<!看完)(?<!写完)(?<!改完)以后(?!再说|再看|再定|再聊|吗)|平时|默认|一律|统一|我习惯|我偏好|不喜欢|喜欢用|别再|(?<!要)不要再|不要每次|别每次|尽量别|"
    r"\b(?:i prefer|prefer using|my style|i usually|by default|don't ever|always use|never use)\b|"
    r"\b(?:don't|do not)\s+(?:use|add|include|put|write)\b)",
    re.IGNORECASE,
)


def is_temporary_instruction(text: str) -> bool:
    return bool(TEMPORARY_QUALIFIER_RE.search(text or ""))


def extract_explicit_remember(text: str) -> Optional[Tuple[str, str, str, List[str]]]:
    """Return (key, title, content, tags) only if the user issued an explicit remember command."""
    clean = (text or "").strip()
    if not clean or clean.endswith(("?", "？")) or is_temporary_instruction(clean):
        return None
    for pat in EXPLICIT_REMEMBER_PATTERNS:
        m = pat.match(clean)
        if not m or not m.group(1):
            continue
        fact = m.group(1).strip(" 。；;，,")
        if len(fact) < 4:
            continue
        # If it matches a canonical facet, reuse its clean key so it stays deduplicated
        for facet_key, title, summary, tags, fpat in CANONICAL_FACETS:
            if fpat.search(fact):
                return facet_key, title, f"{summary}（原话：{fact}）", list(tags)
        digest = hashlib.sha1(fact.lower().encode("utf-8")).hexdigest()[:10]
        title = fact if len(fact) <= 56 else (fact[:53] + "...")
        return f"pref.explicit.{digest}", title, fact, ["explicit"]
    return None


def classify_implicit_observation(text: str) -> Optional[Tuple[str, str, str, List[str]]]:
    """Classify an implicit recurring preference into a canonical facet or normalized observation key.
    Returns None for one-off temporary instructions or non-preference chatter.
    """
    clean = (text or "").strip(" 。；;，,")
    if not clean or len(clean) < 5 or len(clean) > 360:
        return None
    if clean.endswith(("?", "？")):
        return None
    if is_temporary_instruction(clean):
        return None

    # 1. Try canonical semantic facets first (converges paraphrases across conversations!)
    for facet_key, title, summary, tags, pat in CANONICAL_FACETS:
        if pat.search(clean):
            return facet_key, title, summary, list(tags)

    # 2. Fallback: generic recurring preference phrasing -> goes to observation pool (needs >=2 dialogs)
    if IMPLICIT_PREF_RE.search(clean):
        digest = hashlib.sha1(clean.lower().encode("utf-8")).hexdigest()[:10]
        title = clean if len(clean) <= 56 else (clean[:53] + "...")
        return f"obs.pref.{digest}", title, f"观察到的潜在偏好：{clean}", ["observed"]

    return None


def assess_evidence(
    category: str,
    title: str,
    content: str,
    evidence: str = "",
) -> Dict[str, Any]:
    """Assess whether a pitfall/decision write carries verifiable anchors rather than vague speculation.

    Returns {"grounded": bool, "signals": List[str], "reason": str}.
    """
    cat = (category or "").strip().lower()
    if cat not in ("pitfall", "decision"):
        return {"grounded": True, "signals": ["not_required"], "reason": ""}

    clean_ev = (evidence or "").strip()
    combined = f"{title or ''}\n{content or ''}\n{clean_ev}"
    signals: List[str] = []

    if len(clean_ev) >= 4:
        signals.append("explicit_evidence")
    if COMMAND_ANCHOR_RE.search(combined):
        signals.append("command_anchor")
    if PATH_OR_SYMBOL_ANCHOR_RE.search(combined):
        signals.append("path_or_symbol_anchor")
    if ERROR_ANCHOR_RE.search(combined):
        signals.append("error_anchor")

    concrete_anchors = [
        s for s in signals if s in ("command_anchor", "path_or_symbol_anchor", "error_anchor")
    ]

    if cat == "pitfall":
        if PITFALL_CAUSE_FIX_RE.search(combined):
            signals.append("causal_fix")
        grounded = (
            "explicit_evidence" in signals
            or ("causal_fix" in signals and len(concrete_anchors) >= 1)
            or len(concrete_anchors) >= 2
        )
        reason = "" if grounded else (
            "Pitfall lacks concrete evidence anchor (command, file/symbol, or error signature) "
            "or clear cause/fix explanation."
        )
        return {"grounded": grounded, "signals": signals, "reason": reason}

    # decision
    if DECISION_RATIONALE_RE.search(combined):
        signals.append("decision_rationale")
    grounded = (
        "explicit_evidence" in signals
        or (
            "decision_rationale" in signals
            and (
                len(concrete_anchors) >= 1
                or len((content or "").strip()) >= 28
            )
        )
        or len(concrete_anchors) >= 2
    )
    reason = "" if grounded else (
        "Decision lacks explicit evidence anchor (file/command/architecture context) "
        "or concrete trade-off rationale."
    )
    return {"grounded": grounded, "signals": signals, "reason": reason}


def extract_similarity_features(text: str) -> Set[str]:
    """Extract normalized Latin tokens + CJK bigrams for fast zero-dep similarity comparison."""
    cleaned = re.sub(r"观察到的潜在偏好[：:]\s*", "", str(text or ""))
    features: Set[str] = set()
    for match in _SIM_TOKEN_RE.finditer(cleaned):
        chunk = match.group(0)
        if _SIM_CJK_RE.search(chunk):
            chars = list(chunk)
            if len(chars) >= 2:
                for idx in range(len(chars) - 1):
                    bg = chars[idx] + chars[idx + 1]
                    if bg in _SIM_STOPWORDS:
                        continue
                    if chars[idx] in _SIM_STOPWORDS and chars[idx + 1] in _SIM_STOPWORDS:
                        continue
                    features.add(bg)
        else:
            low = chunk.lower().strip("._-/")
            if len(low) >= 2 and low not in _SIM_STOPWORDS:
                features.add(low)
            subparts = [p for p in _SIM_SUBTOKEN_RE.split(low) if len(p) >= 2 and p not in _SIM_STOPWORDS]
            features.update(subparts)
    return features


def _feature_weight(token: str) -> float:
    if token in _SIM_GENERIC:
        return 0.4
    # Concrete Latin/code/numeric identifiers (e.g. pnpm, json, 5432, sqlite, pytest)
    # carry stronger topic identity than CJK sliding-window bigrams.
    if token.isascii():
        return 2.0
    return 1.0


def _weighted_dice(a: Set[str], b: Set[str]) -> Tuple[float, float]:
    """Return (weighted_dice, weighted_containment) over two feature sets."""
    if not a or not b:
        return 0.0, 0.0
    inter = a.intersection(b)
    if not inter:
        return 0.0, 0.0
    w_inter = sum(_feature_weight(t) for t in inter)
    w_a = sum(_feature_weight(t) for t in a)
    w_b = sum(_feature_weight(t) for t in b)
    dice = (2.0 * w_inter) / (w_a + w_b) if (w_a + w_b) > 0 else 0.0
    min_w = min(w_a, w_b)
    containment = (w_inter / min_w) if min_w > 0 else 0.0
    return dice, containment


def compute_text_similarity(
    title_a: str,
    content_a: str,
    title_b: str,
    content_b: str,
) -> float:
    """Compute a [0.0, 1.0] weighted hybrid Dice + containment similarity score over terms & CJK bigrams.

    Guards against false positives on tiny synthetic texts or generic boilerplate words.
    """
    norm_a = re.sub(r"\s+", " ", f"{title_a} {content_a}".strip().lower())
    norm_b = re.sub(r"\s+", " ", f"{title_b} {content_b}".strip().lower())
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    full_a = extract_similarity_features(f"{title_a} {content_a}")
    full_b = extract_similarity_features(f"{title_b} {content_b}")
    if not full_a or not full_b:
        return 0.0

    inter = full_a.intersection(full_b)
    if not inter:
        return 0.0

    specific_inter = [t for t in inter if t not in _SIM_GENERIC]
    full_dice, full_overlap = _weighted_dice(full_a, full_b)
    min_size = min(len(full_a), len(full_b))

    title_fa = extract_similarity_features(title_a)
    title_fb = extract_similarity_features(title_b)
    if title_fa and title_fb:
        title_dice, _ = _weighted_dice(title_fa, title_fb)
    else:
        title_dice = full_dice

    # Guard tiny synthetic strings (e.g. "p0"/"x") and generic-only collisions.
    if len(inter) < 2:
        return min(0.35, full_dice)
    if len(specific_inter) < 1:
        return min(0.35, full_dice * 0.6)
    if len(specific_inter) == 1 and len(inter) < 3 and title_dice < 0.6:
        return min(0.45, full_dice)

    # Blend weighted Dice + containment (handles concise vs verbose paraphrases) + title match.
    containment = full_overlap if (min_size >= 4 and len(specific_inter) >= 2) else full_dice
    score = 0.50 * full_dice + 0.30 * containment + 0.20 * title_dice
    return max(0.0, min(1.0, score))
