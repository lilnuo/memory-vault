#!/usr/bin/env python3
"""Tests for Memory Vault v1.5.0:
- Schema v5 -> v6 migration & read-only startup fast path
- Bi-temporal fact evolution (`supersedes_id`, `supersedes_key`, `valid_until`, `get_evolution_chain`)
- Passive (`inject_count`) vs explicit (`use_count`) hit separation in cold auto-archiving
- True dual-path `Retriever` Protocol + `SqliteVecRetriever` (stdlib cosine fallback + RRF fusion)
- Negation/contrast filtering, CJK overlapping-bigram dedup, cross-stack conflict guard, and `facets.py` hygiene
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from adapters.antigravity.hooks import pre_invocation  # noqa: E402
from memory_vault import cli as cli_mod  # noqa: E402
from memory_vault import db as db_mod  # noqa: E402
from memory_vault.facets import classify_implicit_observation  # noqa: E402
from memory_vault.mcp_server import _handle_tool_call  # noqa: E402
from memory_vault.search import Retriever, reciprocal_rank_fusion  # noqa: E402
from memory_vault.semantic import SqliteVecRetriever  # noqa: E402
from memory_vault.store import MemoryStore  # noqa: E402
from memory_vault.tokenizer import count_independent_terms, extract_negated_terms  # noqa: E402


class DeterministicTopicEmbedder:
    """Tiny offline deterministic embedder mapping concept clusters to orthogonal unit axes."""

    dimension = 4

    def _encode_one(self, text: str) -> List[float]:
        low = text.lower()
        # Axis 0: cron / timezone / batch job shifted 8 hours
        a0 = 1.0 if any(k in low for k in ("cron", "utc", "tzdata", "八个小时", "跑批", "时区")) else 0.0
        # Axis 1: redis / cache / memory OOM / ttl
        a1 = 1.0 if any(k in low for k in ("redis", "ttl", "oom", "缓存", "吃爆")) else 0.0
        # Axis 2: sqlite / wal / locking
        a2 = 1.0 if any(k in low for k in ("sqlite", "wal", "locked", "抢锁", "单文件库")) else 0.0
        # Axis 3: fallback neutral
        a3 = 0.05
        return [a0, a1, a2, a3]

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._encode_one(t) for t in texts]


class TempVaultMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "vault" / "memories.db"
        self._env = mock.patch.dict(os.environ, {"MEMORY_VAULT_DB": str(self.db)})
        self._env.start()
        self.store = MemoryStore(db_path=self.db)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class SchemaV6AndEvolutionTests(TempVaultMixin, unittest.TestCase):
    def test_v5_database_migrates_smoothly_to_v6_and_fast_path_respects_lock(self) -> None:
        v5_db = self.tmp / "legacy_v5.db"
        conn = sqlite3.connect(str(v5_db))
        conn.executescript(
            """
            CREATE TABLE memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE,
                category TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'global',
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                evidence TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                importance INTEGER NOT NULL DEFAULT 3,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_accessed_at TEXT,
                archived_at TEXT,
                protected INTEGER NOT NULL DEFAULT 0,
                source_doc TEXT NOT NULL DEFAULT '',
                revision TEXT NOT NULL DEFAULT '',
                idempotency_key TEXT
            );
            CREATE VIRTUAL TABLE memories_fts USING fts5(memory_id UNINDEXED, header_tokens, body_tokens, tokenize='unicode61');
            INSERT INTO memories(key, category, scope, title, content, tags, importance, created_at, updated_at)
            VALUES ('k.v5', 'decision', 'global', 'Legacy v5 decision', 'Use Jest for unit tests', 'test', 4, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO memories_fts(memory_id, header_tokens, body_tokens)
            VALUES (1, 'legacy v5 decision test', 'decision use jest for unit tests');
            PRAGMA user_version = 5;
            """
        )
        conn.commit()
        conn.close()

        migrated = MemoryStore(db_path=v5_db, auto_mirror=False)
        self.assertEqual(migrated.stats()["total"], 1)
        with sqlite3.connect(str(v5_db)) as c:
            uv = c.execute("PRAGMA user_version;").fetchone()[0]
            cols = {r[1] for r in c.execute("PRAGMA table_info(memories)").fetchall()}
        self.assertEqual(uv, db_mod.SCHEMA_VERSION)
        for col in ("supersedes_id", "superseded_by", "valid_until", "inject_count", "use_count"):
            self.assertIn(col, cols)

        # Read-only fast path must succeed while another connection holds an exclusive write lock.
        lock_conn = sqlite3.connect(str(v5_db), timeout=1.0, isolation_level=None)
        try:
            lock_conn.execute("BEGIN IMMEDIATE;")
            reopened = MemoryStore(db_path=v5_db, auto_mirror=False)
            self.assertEqual(reopened.stats()["total"], 1)
        finally:
            lock_conn.execute("ROLLBACK;")
            lock_conn.close()

    def test_supersede_chain_exclusion_protection_mcp_and_cli(self) -> None:
        v1, act1 = self.store.save(
            category="decision",
            key="dec.test_runner_v1",
            title="Frontend tests use Jest",
            content="All frontend unit tests run with jestoldtok.",
            evidence="file: package.json",
            importance=4,
            protected=True,
            source_doc="docs/testing.md",
            revision="rev-1",
        )
        self.assertEqual(act1, "created")

        # Protected memory cannot be superseded without a new revision or allow_protected_update.
        blocked, b_act = self.store.save(
            category="decision",
            key="dec.test_runner_v2",
            title="Frontend tests use Vitest",
            content="Migrate frontend unit tests to vitestnewtok.",
            evidence="file: vitest.config.ts",
            importance=4,
            supersedes_key="dec.test_runner_v1",
        )
        self.assertEqual(b_act, "blocked_protected")
        self.assertTrue(blocked["blocked"])

        # Same source_doc with strictly newer revision succeeds and retires v1.
        v2, act2 = self.store.save(
            category="decision",
            key="dec.test_runner_v2",
            title="Frontend tests use Vitest",
            content="Migrate frontend unit tests to vitestnewtok.",
            evidence="file: vitest.config.ts",
            importance=4,
            source_doc="docs/testing.md",
            revision="rev-2",
            supersedes_key="dec.test_runner_v1",
        )
        self.assertEqual(act2, "created")
        self.assertEqual(v2["supersedes_id"], v1["id"])

        # Default search/list/startup/mirror exclude superseded v1.
        self.assertEqual(self.store.search("jestoldtok", record_hits=False), [])
        self.assertEqual(len(self.store.search("jestoldtok", include_superseded=True, record_hits=False)), 1)
        self.assertEqual([m["key"] for m in self.store.list_memories()], ["dec.test_runner_v2"])
        self.assertEqual(len(self.store.list_memories(include_superseded=True)), 2)
        pinned, indexed = self.store.get_startup_bundle()
        self.assertNotIn(v1["id"], {m["id"] for m in pinned + indexed})
        self.assertNotIn("jestoldtok", self.store.mirror_path.read_text(encoding="utf-8"))
        self.assertEqual(self.store.stats()["superseded_count"], 1)

        # Evolution chain works forward and backward through MCP and CLI.
        chain = self.store.get_evolution_chain(key="dec.test_runner_v2")
        self.assertEqual([c["key"] for c in chain], ["dec.test_runner_v1", "dec.test_runner_v2"])
        self.assertIsNotNone(chain[0]["valid_until"])
        self.assertEqual(chain[0]["superseded_by"], v2["id"])

        mcp_get = json.loads(
            _handle_tool_call(self.store, "memory_get", {"keys": ["dec.test_runner_v2"], "include_history": True})["content"][0]["text"]
        )
        self.assertEqual([c["key"] for c in mcp_get["evolution_chains"]["dec.test_runner_v2"]], ["dec.test_runner_v1", "dec.test_runner_v2"])

        with mock.patch("sys.stdout") as fake_out:
            buf: List[str] = []
            fake_out.write.side_effect = buf.append
            rc = cli_mod.main(["--db", str(self.db), "history", "dec.test_runner_v1"])
        self.assertEqual(rc, 0)
        parsed = json.loads("".join(buf))
        self.assertEqual(parsed["count"], 2)


class HitSeparationArchiveTests(TempVaultMixin, unittest.TestCase):
    def test_passive_inject_only_entries_still_auto_archive_while_used_entries_survive(self) -> None:
        passive, _ = self.store.save(
            category="pitfall",
            key="pit.passive_only",
            title="Passive only pitfall",
            content="现象: err_passive_1 | 根因: old | 避坑: none",
            importance=3,
        )
        active, _ = self.store.save(
            category="pitfall",
            key="pit.explicit_use",
            title="Explicitly used pitfall",
            content="现象: err_active_1 | 根因: useful | 避坑: keep",
            importance=3,
        )

        # Simulate passive PreInvocation injections only on `passive`, explicit tool use on `active`.
        self.store.get_many(ids=[passive["id"]], record_hits=True, hit_kind="inject")
        self.store.get_many(ids=[passive["id"]], record_hits=True, hit_kind="inject")
        self.store.get_many(ids=[active["id"]], record_hits=True, hit_kind="use")

        p_row = self.store.get_many(ids=[passive["id"]], record_hits=False)[0]
        a_row = self.store.get_many(ids=[active["id"]], record_hits=False)[0]
        self.assertEqual((p_row["hit_count"], p_row["inject_count"], p_row["use_count"]), (2, 2, 0))
        self.assertEqual((a_row["hit_count"], a_row["inject_count"], a_row["use_count"]), (1, 0, 1))

        future = datetime.now(timezone.utc) + timedelta(days=120)
        sweep = self.store.auto_archive_stale(mid_importance_days=90, now_dt=future)
        self.assertIn(passive["id"], sweep["archived_ids"])
        self.assertNotIn(active["id"], sweep["archived_ids"])


class DualPathHybridRetrieverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "hybrid.db"
        self.embedder = DeterministicTopicEmbedder()
        self.retriever = SqliteVecRetriever(self.embedder, model_label="det-test-v1", min_score=0.3)
        self.store = MemoryStore(db_path=self.db, auto_mirror=False, retriever=self.retriever)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_lexical_overlap_query_recalled_via_dual_path_retriever_and_lifecycle_synced(self) -> None:
        self.assertIsInstance(self.retriever, Retriever)
        cron_mem, _ = self.store.save(
            category="pitfall",
            key="ho.cron_utc",
            title="Docker 容器 Cron 默认 UTC 时区",
            content="安装 tzdata 并设置 TZ=Asia/Shanghai。",
            tags=["docker", "cron", "utc"],
            importance=4,
        )
        self.store.save(
            category="pitfall",
            key="ho.redis_oom",
            title="Redis pipeline 漏设 TTL 引发 OOM",
            content="设置 expire 并监控内存。",
            tags=["redis", "ttl", "oom"],
            importance=4,
        )

        # Lexical-only FTS5 misses zero-overlap query completely.
        zero_overlap_q = "线上跑批任务每天凌晨总是提前整整八个小时触发"
        pure_lex_store = MemoryStore(db_path=self.db, auto_mirror=False)
        self.assertEqual(pure_lex_store.search(zero_overlap_q, drop_stopwords=True, record_hits=False), [])

        hybrid_hits = self.store.search(zero_overlap_q, drop_stopwords=True, record_hits=False)
        self.assertGreaterEqual(len(hybrid_hits), 1)
        self.assertEqual(hybrid_hits[0]["key"], "ho.cron_utc")
        self.assertIn("semantic", hybrid_hits[0]["retrieval_sources"])
        self.assertGreater(hybrid_hits[0]["semantic_score"], 0.9)

        # RRF fusion merges overlapping hits cleanly.
        fused = reciprocal_rank_fusion(
            [{"id": 1, "importance": 3, "updated_at": "2026-01-01"}, {"id": 2, "importance": 3, "updated_at": "2026-01-01"}],
            [{"id": 2, "importance": 3, "updated_at": "2026-01-01", "semantic_score": 0.9}],
        )
        self.assertEqual(fused[0]["id"], 2)
        self.assertEqual(fused[0]["retrieval_sources"], ["lexical", "semantic"])

        # Delete removes embedding row cleanly.
        self.store.delete(memory_id=cron_mem["id"])
        with self.store._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ?",
                (cron_mem["id"],),
            ).fetchone()[0]
        self.assertEqual(cnt, 0)


class NegationCjkAndFacetsTests(TempVaultMixin, unittest.TestCase):
    def test_negation_extraction_and_overlapping_cjk_bigram_dedup(self) -> None:
        self.assertIn("nginx", extract_negated_terms("Nginx 以外的 HAProxy TCP 四层健康检查"))
        self.assertIn("mysql", extract_negated_terms("不是 MySQL 而是 PostgreSQL 端口冲突"))
        self.assertIn("docker", extract_negated_terms("How to run locally without Docker"))

        self.assertEqual(count_independent_terms(["找不", "不到"]), 1)
        self.assertEqual(count_independent_terms(["不生", "生效"]), 1)
        self.assertEqual(count_independent_terms(["端口", "冲突"]), 2)
        self.assertEqual(count_independent_terms(["vite", "端口", "冲突"]), 3)

    def test_cross_stack_conflict_guard_and_facets_false_positive_fixes(self) -> None:
        self.store.save(
            category="pitfall",
            key="ho.safari_vh",
            title="iOS Safari 100vh 底部按钮被遮挡",
            content="使用 100dvh 替代 100vh。",
            tags=["ios", "safari", "css"],
            importance=3,
        )
        hits = self.store.search("SwiftUI NavigationStack 在 iOS 17 上的闪退", drop_stopwords=True, record_hits=False)
        gated = [h for h in hits if pre_invocation._is_contextually_relevant(h)]
        self.assertEqual(gated, [])

        self.assertIsNone(classify_implicit_observation("答案过于简洁了，把常规做法也写出来"))
        self.assertIsNone(classify_implicit_observation("你读了github上的仓库吗，读完以后有什么问题连带着一起改了"))
        self.assertIsNone(classify_implicit_observation("哦哦，那以后再说，我目前不知道先分享什么"))
        self.assertIsNone(classify_implicit_observation("要不要再测，基数太少了"))
        # Genuine concise preference must still classify cleanly.
        self.assertEqual(classify_implicit_observation("以后回答保持简洁，先给结论")[0], "pref.style.concise")


if __name__ == "__main__":
    unittest.main()
