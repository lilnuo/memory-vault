#!/usr/bin/env python3
"""Zero-dependency CLI for Memory Vault (`memory-vault-cli`)."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from memory_vault import __version__
from memory_vault.store import MemoryStore, VALID_CATEGORIES


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _render_runtime_markdown(report: Dict[str, Any]) -> str:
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


def _client_config_snippet(client: str, *, with_hooks: bool = False) -> Dict[str, Any]:
    if client == "antigravity":
        return {
            "mcpServers": {
                "store": {
                    "command": "memory-vault-mcp",
                    "args": [],
                }
            }
        }
    if client in ("claude-code", "cursor", "generic"):
        cfg: Dict[str, Any] = {
            "mcpServers": {
                "memory-vault": {
                    "command": "memory-vault-mcp",
                    "args": [],
                }
            }
        }
        if client == "claude-code" and with_hooks:
            hooks_dir = "/path/to/memory-vault/adapters/claude-code"
            cfg["hooks"] = {
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"python3 {hooks_dir}/session_start.py",
                            }
                        ]
                    }
                ],
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"python3 {hooks_dir}/user_prompt_submit.py",
                            }
                        ]
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"python3 {hooks_dir}/stop_collector.py",
                            }
                        ]
                    }
                ],
            }
        return cfg
    raise ValueError(f"Unsupported client: {client}")


def _run_doctor(store: MemoryStore) -> Dict[str, Any]:
    checks: Dict[str, Any] = {
        "version": __version__,
        "python_version": sys.version.split()[0],
        "python_39_plus": sys.version_info >= (3, 9),
        "sqlite_version": sqlite3.sqlite_version,
        "db_path": str(store.db_path),
        "db_exists": store.db_path.exists(),
        "mirror_path": str(store.mirror_path),
        "mirror_exists": store.mirror_path.exists(),
    }
    with store._connect() as conn:
        cols = sorted(r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall())
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        fts_ok = True
        try:
            conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()
        except sqlite3.DatabaseError:
            fts_ok = False
    checks["journal_mode"] = str(journal)
    checks["schema_version"] = user_version
    checks["fts5_ready"] = fts_ok
    checks["schema_v14_ready"] = ("evidence" in cols and "archived_at" in cols)
    checks["schema_v15_ready"] = (
        user_version >= 6
        and {"supersedes_id", "superseded_by", "valid_until", "inject_count", "use_count"}.issubset(set(cols))
    )
    checks["mirror_dirty"] = store.get_meta("mirror_dirty", "0") == "1"
    checks["stats"] = store.stats()
    checks["ok"] = bool(checks["python_39_plus"] and checks["fts5_ready"] and checks["schema_v15_ready"])
    return checks


def _parse_id_or_key(raw: str) -> Dict[str, Any]:
    s = raw.strip()
    if s.isdigit():
        return {"memory_id": int(s), "key": None}
    return {"memory_id": None, "key": s}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory-vault-cli",
        description="CLI for managing local Memory Vault cross-conversation memories.",
    )
    parser.add_argument("--db", type=str, default=None, help="Override memories.db path.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    p_stats = sub.add_parser("stats", help="Show vault statistics or anonymized runtime report.")
    p_stats.add_argument("--anonymized", action="store_true", help="Export strictly anonymized runtime report.")
    p_stats.add_argument("--format", choices=["json", "markdown"], default="json")

    p_list = sub.add_parser("list", help="List memories.")
    p_list.add_argument("--category", choices=list(VALID_CATEGORIES), default=None)
    p_list.add_argument("--scope", type=str, default=None)
    p_list.add_argument("--only-auto", action="store_true")
    p_list.add_argument("--only-archived", action="store_true")
    p_list.add_argument("--include-archived", action="store_true")
    p_list.add_argument("--include-superseded", action="store_true")
    p_list.add_argument("--min-importance", type=int, default=1)
    p_list.add_argument("--limit", type=int, default=30)

    p_search = sub.add_parser("search", help="Full-text search memories.")
    p_search.add_argument("query", type=str)
    p_search.add_argument("--category", choices=list(VALID_CATEGORIES), default=None)
    p_search.add_argument("--scope", type=str, default=None)
    p_search.add_argument("--include-archived", action="store_true")
    p_search.add_argument("--include-superseded", action="store_true")
    p_search.add_argument("--limit", type=int, default=8)

    p_save = sub.add_parser("save", help="Save or update a memory.")
    p_save.add_argument("--category", choices=list(VALID_CATEGORIES), required=True)
    p_save.add_argument("--title", required=True)
    p_save.add_argument("--content", required=True)
    p_save.add_argument("--key", default=None)
    p_save.add_argument("--scope", default="global")
    p_save.add_argument("--tags", default="")
    p_save.add_argument("--importance", type=int, default=3)
    p_save.add_argument("--evidence", default=None)
    p_save.add_argument("--evidence-policy", choices=["warn", "stage", "reject"], default="warn")
    p_save.add_argument("--on-similar", choices=["ignore", "merge", "conflict"], default="ignore")
    p_save.add_argument("--supersedes-id", type=int, default=None)
    p_save.add_argument("--supersedes-key", default=None)
    p_save.add_argument("--valid-until", default=None)

    p_hist = sub.add_parser("history", help="Show bi-temporal evolution chain for a memory ID or key.")
    p_hist.add_argument("target", help="Numeric memory ID or semantic key.")

    p_arch = sub.add_parser("archive", help="Archive an active memory by ID or key (★5 exempt).")
    p_arch.add_argument("target", help="Numeric memory ID or semantic key.")

    p_rest = sub.add_parser("restore", help="Restore an archived memory by ID or key.")
    p_rest.add_argument("target", help="Numeric memory ID or semantic key.")

    p_sweep = sub.add_parser("sweep", help="Auto-archive stale zero-hit cold memories.")
    p_sweep.add_argument("--auto-days", type=int, default=30)
    p_sweep.add_argument("--low-days", type=int, default=60)
    p_sweep.add_argument("--mid-days", type=int, default=90)
    p_sweep.add_argument("--dry-run", action="store_true")

    p_purge = sub.add_parser("purge", help="Permanently delete archived memories.")
    p_purge.add_argument("--id", type=int, default=None)
    p_purge.add_argument("--older-than-days", type=int, default=None)
    p_purge.add_argument("--forget", action="store_true", help="Write SHA-256 tombstones.")

    p_export = sub.add_parser("export", help="Export active memories to Markdown.")
    p_export.add_argument("--scope", type=str, default=None)
    p_export.add_argument("--out", type=str, default=None)
    p_export.add_argument("--force", action="store_true", help="Overwrite MEMORIES.md even if manually edited.")

    p_sync_md = sub.add_parser("sync-md", help="Sync manual edits from MEMORIES.md back into SQLite.")
    p_sync_md.add_argument("--file", type=str, default=None, help="Override Markdown file path.")
    p_sync_md.add_argument("--dry-run", action="store_true", help="Preview changes without modifying DB.")
    p_sync_md.add_argument("--force", action="store_true", help="Allow updating protected memories and force mirror refresh.")

    p_cons = sub.add_parser("consolidate", help="Merge near-duplicate memories and archive stale cold entries.")
    p_cons.add_argument("--dry-run", action="store_true", help="Preview merges and archives without mutating DB.")
    p_cons.add_argument("--threshold", type=float, default=0.72, help="Similarity threshold for duplicate merges.")
    p_cons.add_argument("--auto-days", type=int, default=30)
    p_cons.add_argument("--low-days", type=int, default=60)
    p_cons.add_argument("--mid-days", type=int, default=90)

    sub.add_parser("doctor", help="Run health and schema diagnostics on the local vault.")

    p_cfg = sub.add_parser("client-config", help="Print MCP client configuration snippet.")
    p_cfg.add_argument(
        "--client",
        choices=["antigravity", "claude-code", "cursor", "generic"],
        default="generic",
    )
    p_cfg.add_argument("--with-hooks", action="store_true", help="Include Claude Code lifecycle hooks snippet.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "client-config":
        _print_json(_client_config_snippet(args.client, with_hooks=bool(args.with_hooks)))
        return 0

    store = MemoryStore(db_path=Path(args.db) if args.db else None)

    try:
        if args.command == "doctor":
            diag = _run_doctor(store)
            _print_json(diag)
            return 0 if diag["ok"] else 1

        if args.command == "stats":
            if args.anonymized:
                rep = store.runtime_report()
                if args.format == "markdown":
                    sys.stdout.write(_render_runtime_markdown(rep))
                else:
                    _print_json(rep)
            else:
                _print_json(store.stats())
            return 0

        if args.command == "list":
            scopes = [args.scope] if args.scope else None
            rows = store.list_memories(
                category=args.category,
                scopes=scopes,
                min_importance=args.min_importance,
                only_auto=args.only_auto,
                only_archived=args.only_archived,
                include_archived=args.include_archived,
                include_superseded=args.include_superseded,
                limit=args.limit,
            )
            _print_json({"count": len(rows), "memories": rows})
            return 0

        if args.command == "search":
            scopes = [args.scope] if args.scope else None
            rows = store.search(
                args.query,
                category=args.category,
                scopes=scopes,
                include_archived=args.include_archived,
                include_superseded=args.include_superseded,
                limit=args.limit,
                record_hits=False,
            )
            _print_json({"count": len(rows), "memories": rows})
            return 0

        if args.command == "save":
            rec, action = store.save(
                category=args.category,
                title=args.title,
                content=args.content,
                key=args.key,
                scope=args.scope,
                tags=args.tags,
                importance=args.importance,
                evidence=args.evidence,
                evidence_policy=args.evidence_policy,
                on_similar=args.on_similar,
                supersedes_id=args.supersedes_id,
                supersedes_key=args.supersedes_key,
                valid_until=args.valid_until,
            )
            _print_json({"action": action, "memory": rec})
            return 0

        if args.command == "history":
            chain = store.get_evolution_chain(**_parse_id_or_key(args.target))
            _print_json({"count": len(chain), "chain": chain})
            return 0

        if args.command == "archive":
            res = store.archive(**_parse_id_or_key(args.target))
            if res is None:
                sys.stderr.write("Memory not found\n")
                return 1
            _print_json({"archived": True, "memory": res})
            return 0

        if args.command == "restore":
            res = store.unarchive(**_parse_id_or_key(args.target))
            if res is None:
                sys.stderr.write("Memory not found\n")
                return 1
            _print_json({"restored": True, "memory": res})
            return 0

        if args.command == "sweep":
            res = store.auto_archive_stale(
                auto_days=args.auto_days,
                low_importance_days=args.low_days,
                mid_importance_days=args.mid_days,
                dry_run=args.dry_run,
            )
            _print_json(res)
            return 0

        if args.command == "purge":
            res = store.purge_archived(
                memory_id=args.id,
                older_than_days=args.older_than_days,
                forget=args.forget,
            )
            _print_json(res)
            return 0

        if args.command == "export":
            scopes = [args.scope] if args.scope else None
            out_p = Path(args.out) if args.out else (store.mirror_path if args.force else None)
            md, saved = store.export_markdown(
                scopes=scopes,
                output_path=out_p,
                enforce_path_whitelist=False,
                force_mirror=bool(args.force),
            )
            if saved:
                sys.stdout.write(f"Exported to: {saved}\n")
            else:
                sys.stdout.write(md)
            return 0

        if args.command == "sync-md":
            res = store.sync_from_markdown(
                md_path=Path(args.file) if args.file else None,
                dry_run=bool(args.dry_run),
                force=bool(args.force),
            )
            _print_json(res)
            return 0

        if args.command == "consolidate":
            res = store.consolidate(
                dry_run=bool(args.dry_run),
                similarity_threshold=float(args.threshold),
                auto_days=int(args.auto_days),
                low_importance_days=int(args.low_days),
                mid_importance_days=int(args.mid_days),
            )
            _print_json(res)
            return 0
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
