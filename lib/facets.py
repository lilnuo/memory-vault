from __future__ import annotations

import hashlib
import re
from typing import List, Optional, Tuple

# Qualifiers indicating a temporary, one-off instruction rather than a standing preference.
TEMPORARY_QUALIFIER_RE = re.compile(
    r"(?:这次|这回|今天先|暂时|临时|先别|先不用|先跳过|就这一次|仅本次|姑且|"
    r"\b(?:this time|for now|temporarily|just once|only today|skip for now)\b)",
    re.IGNORECASE,
)

# Explicit remember directives that bypass the multi-session observation threshold.
EXPLICIT_REMEMBER_PATTERNS = [
    re.compile(r"^(?:请)?(?:记住|记一下|帮我记(?:着|住)?)(?:一下)?[：:，,\s]*(.+)$"),
    re.compile(r"^(?:以后|往后|从现在起)(?:一律|必须|务必|永远)[：:，,\s]*(.+)$"),
    re.compile(r"^(?:please\s+)?(?:always\s+)?remember(?:\s+that)?[:,\s]+(.+)$", re.IGNORECASE),
]

# Canonical developer preference facets so paraphrases across distinct dialogs converge.
# Tuple format: (facet_key, canonical_title, canonical_summary, tags, regex)
CANONICAL_FACETS: List[Tuple[str, str, str, List[str], re.Pattern[str]]] = [
    (
        "pref.style.concise",
        "回答保持简洁直给",
        "用户偏好精简直接的表达，先给结论和核心干货，避免冗长客套与废话。",
        ["style", "concise"],
        re.compile(r"(?:精简|简洁|简短|别废话|少废话|长话短说|直接给结论|别长篇大论|言简意赅|\b(?:concise|brief|tl;dr|keep it short|shorter)\b)", re.IGNORECASE),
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
    r"(?:以后|平时|默认|一律|统一|我习惯|我偏好|不喜欢|喜欢用|别再|不要再|不要每次|别每次|尽量别|"
    r"\b(?:i prefer|prefer using|my style|i usually|by default|don't ever|always use|never use)\b)",
    re.IGNORECASE,
)


def is_temporary_instruction(text: str) -> bool:
    return bool(TEMPORARY_QUALIFIER_RE.search(text or ""))


def extract_explicit_remember(text: str) -> Optional[Tuple[str, str, str, List[str]]]:
    """Return (key, title, content, tags) only if the user issued an explicit remember command."""
    clean = (text or "").strip()
    if not clean:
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
