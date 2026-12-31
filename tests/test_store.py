#!/usr/bin/env python3
"""Unit tests for modular store architecture: db migrations, tokenizer, multi-column FTS5, Reranker, logger."""
from __future__ import annotations

import io
import json
import logging
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from lib import db as db_mod  # noqa: E402
from lib import logger as logger_mod  # noqa: E402
from lib import search as search_mod  # noqa: E402
from lib import tokenizer as tok_mod  # noqa: E402
from lib.store import MemoryStore  # noqa: E402


class CustomReverseReranker:
    """Custom Reranker implementing `Reranker` Protocol to verify pluggability."""

    def rerank(
        self,
        query: str,
        terms: Sequence[str],
        candidates: List[Dict[str, Any]],
        *,
        scopes: Optional[Sequence[str]] = None,
        now_dt: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        for c in candidates:
            c["rank_score"] = 100.0 if "boost_me" in c["tags"] else 1.0
        candidates.sort(key=lambda r: r["rank_score"], reverse=True)
        return candidates


class ModularStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "vault" / "memories.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_legacy_single_column_fts_migrates_to_v4_multi_column(self):
        legacy_db = self.db.parent / "legacy_v3.db"
        self.db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE,
                category TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'global',
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                importance INTEGER NOT NULL DEFAULT 3,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_accessed_at TEXT
            );
            CREATE VIRTUAL TABLE memories_fts USING fts5(memory_id UNINDEXED, tokens, tokenize='unicode61');
            INSERT INTO memories(key, category, scope, title, content, tags, importance, created_at, updated_at)
            VALUES ('pitfall.old_fts', 'pitfall', 'global', 'Redis OOM 告警', '现象: 内存爆满 | 根因: 漏设 TTL', 'redis,cache', 4, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO memories_fts(memory_id, tokens) VALUES (1, 'redis oom');
            """
        )
        conn.commit()
        conn.close()

        store = MemoryStore(db_path=legacy_db, auto_mirror=False)
        with store._connect() as c:
            uv = c.execute("PRAGMA user_version;").fetchone()[0]
            fts_cols = {r["name"] for r in c.execute("PRAGMA table_info(memories_fts)").fetchall()}
        self.assertEqual(uv, db_mod.SCHEMA_VERSION)
        self.assertEqual(fts_cols, {"memory_id", "header_tokens", "body_tokens"})

        hits = store.search("Redis TTL", record_hits=False)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["key"], "pitfall.old_fts")

    def test_search_uses_stored_fts_tokens_without_retokenizing(self):
        store = MemoryStore(db_path=self.db, auto_mirror=False)
        store.save(
            category="pitfall",
            key="pitfall.header_boost",
            title="Kubernetes Ingress 502 超时",
            content="调整 proxy-read-timeout 避免上游超时断开",
            tags=["k8s", "ingress"],
            importance=4,
        )
        with mock.patch.object(tok_mod, "tokenize_for_index", side_effect=AssertionError("should not re-tokenize during search")):
            hits = store.search("Kubernetes Ingress 502", record_hits=False)
        self.assertEqual(len(hits), 1)
        self.assertIn("kubernetes", hits[0]["header_specific_hits"])

    def test_pluggable_reranker_protocol(self):
        self.assertIsInstance(search_mod.BigramDecayReranker(), search_mod.Reranker)
        custom = CustomReverseReranker()
        self.assertIsInstance(custom, search_mod.Reranker)

        store = MemoryStore(db_path=self.db, auto_mirror=False, reranker=custom)
        store.save(category="pitfall", key="k1", title="Docker 网络超时", content="Docker daemon 超时排查", importance=5)
        store.save(category="pitfall", key="k2", title="Docker 镜像拉取慢", content="Docker 镜像加速配置", tags=["boost_me"], importance=3)

        hits = store.search("Docker", record_hits=False)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["key"], "k2")
        self.assertEqual(hits[0]["rank_score"], 100.0)

    def test_structured_jsonl_logger_never_writes_stdout(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            logger_mod.log_event(
                "unit_test_event",
                component="test",
                level=logging.WARNING,
                db_path=self.db,
                sample_count=42,
            )
        self.assertEqual(buf.getvalue(), "")
        log_file = self.db.parent / "memory-vault.log"
        self.assertTrue(log_file.is_file())
        lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(rec["event"] == "unit_test_event" and rec["sample_count"] == 42 for rec in lines))


if __name__ == "__main__":
    unittest.main()
