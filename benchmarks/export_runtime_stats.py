#!/usr/bin/env python3
"""Export strictly anonymized daily runtime statistics from a real local Memory Vault DB.

Outputs only aggregate counts, distributions, reuse rates, and injection char/token estimates
— never titles, contents, semantic keys, evidence strings, or filesystem paths.

Usage:
  python3 benchmarks/export_runtime_stats.py
  python3 benchmarks/export_runtime_stats.py --db ~/.gemini/memory-vault/memories.db --format markdown
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from lib.store import MemoryStore  # noqa: E402


def render_runtime_markdown(report: Dict[str, Any]) -> str:
    mem = report["memories"]
    prov = report["provenance"]
    gov = report["governance"]
    reuse = report["retrieval_reuse"]
    cost = report["startup_injection_cost"]
    cats = ", ".join(f"{k}={v}" for k, v in sorted(mem["by_category"].items())) or "none"
    imps = ", ".join(f"{k}={v}" for k, v in sorted(mem["by_importance"].items())) or "none"
    buckets = reuse["hit_buckets"]
    return "\n".join(
        [
            "# Memory Vault 脱敏日常运行统计",
            "",
            f"- 导出时间 (UTC): `{report['generated_at_utc']}`",
            f"- 累计跨度天数: `{report['days_since_first_memory']} 天`",
            "- 隐私声明: 仅含脱敏聚合计数，不含任何标题、正文、Key 或本地路径。",
            "",
            "| 指标 | 实测值 |",
            "| :--- | :--- |",
            f"| 活跃记忆 / 冷归档记忆 | `{mem['active_total']}` / `{mem['archived_total']}` |",
            f"| 分类分布 | `{cats}` |",
            f"| 星级分布 | `{imps}` |",
            f"| 全局 / 项目隔离（涉及仓库数） | `{mem['global_count']}` / `{mem['project_scoped_count']}`（`{mem['distinct_project_scopes']}` 个） |",
            f"| 来源分布（人工 / 自动晋升 / 自动捕获） | `{prov['curated']}` / `{prov['auto_promoted']}` / `{prov['auto_captured']}` |",
            f"| 踩坑与决策依据锚点覆盖率 | `{prov['pitfall_decision_evidence_coverage_pct']}%` |",
            f"| 观察池（观察中 / 已晋升 / 已忽略） | `{gov['observations_observing']}` / `{gov['observations_promoted']}` / `{gov['observations_dismissed']}` |",
            f"| 防复生墓碑总数 | `{gov['tombstone_count']}` |",
            f"| 累计命中 / 复用率 (`hit>0`) | `{reuse['total_hits']}` 次 / `{reuse['reuse_rate_pct']}%`（`0={buckets['zero']}, 1-3={buckets['1_to_3']}, 4-10={buckets['4_to_10']}, >10={buckets['over_10']}`） |",
            f"| SessionStart 启动注入成本 | `{cost['pinned_full_count']}` 全文 + `{cost['indexed_compact_count']}` 索引 = `{cost['chars']}` 字符（~`{cost['est_tokens']}` tok） |",
            "",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Export anonymized Memory Vault runtime statistics.")
    parser.add_argument("--db", type=str, default=None, help="Path to memories.db (defaults to MEMORY_VAULT_DB or ~/.gemini/memory-vault/memories.db)")
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    parser.add_argument("--out", type=str, default=None, help="Optional output file path")
    args = parser.parse_args()

    store = MemoryStore(db_path=Path(args.db) if args.db else None, auto_mirror=False)
    report = store.runtime_report()
    output = render_runtime_markdown(report) if args.format == "markdown" else (json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)


if __name__ == "__main__":
    main()
