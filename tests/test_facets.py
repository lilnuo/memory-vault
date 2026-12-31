#!/usr/bin/env python3
"""Unit tests for `lib/facets.py`: temporary filters, canonical facets, evidence check, similarity."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from lib.facets import (  # noqa: E402
    assess_evidence,
    classify_implicit_observation,
    compute_text_similarity,
    extract_explicit_remember,
    is_temporary_instruction,
)


class FacetsTests(unittest.TestCase):
    def test_temporary_instructions_blocked_from_implicit_observation(self):
        for s in (
            "这次先跳过单元测试",
            "今天先别改无关代码",
            "for now use npm instead of pnpm",
            "just once skip ruff check",
        ):
            self.assertTrue(is_temporary_instruction(s), s)
            self.assertIsNone(classify_implicit_observation(s), s)

    def test_canonical_facets_converge_paraphrases(self):
        a = classify_implicit_observation("别废话，直接给结论")
        b = classify_implicit_observation("回答精简点，别长篇大论")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertEqual(a[0], "pref.style.concise")
        self.assertEqual(a[0], b[0])

    def test_explicit_remember_extracts_canonical_and_custom(self):
        exp_pnpm = extract_explicit_remember("记住：前端项目优先用 pnpm")
        self.assertIsNotNone(exp_pnpm)
        self.assertEqual(exp_pnpm[0], "pref.tool.pnpm")

        exp_custom = extract_explicit_remember("记住：核心插件代码必须兼容 Python 3.9")
        self.assertIsNotNone(exp_custom)
        self.assertTrue(exp_custom[0].startswith("pref.explicit."))

    def test_evidence_assessment_for_pitfall_and_decision(self):
        self.assertTrue(assess_evidence("preference", "简洁", "简短回答")["grounded"])
        self.assertFalse(assess_evidence("pitfall", "可能有点问题", "以后多注意一下")["grounded"])
        self.assertTrue(
            assess_evidence(
                "pitfall",
                "端口冲突",
                "现象: EADDRINUSE | 根因: 5173 被旧进程占用 | 避坑: 改用 5174",
            )["grounded"]
        )
        self.assertTrue(
            assess_evidence("decision", "采用 SQLite WAL", "换个写法", evidence="file: memory_vault/db.py")["grounded"]
        )

    def test_weighted_similarity_boundaries(self):
        # Paraphrase scores strongly higher than negative same-domain pair
        self.assertGreaterEqual(
            compute_text_similarity(
                "前端项目优先使用 pnpm",
                "Node 项目统一使用 pnpm 管理依赖，不要混用 npm 或 yarn",
                "Node 前端统一用 pnpm",
                "前端项目全部用 pnpm 装包，避免混用 npm 和 yarn",
            ),
            0.52,
        )
        # Same domain, different topic scores low
        self.assertLess(
            compute_text_similarity(
                "Python 代码统一用 ruff",
                "Python 仓库用 ruff check 和 ruff format",
                "Python 单测优先使用 pytest",
                "Python 项目单元测试统一使用 pytest 运行",
            ),
            0.35,
        )
        # Tiny synthetic strings never collide
        self.assertLess(compute_text_similarity("p0", "x", "p1", "x"), 0.4)


if __name__ == "__main__":
    unittest.main()
