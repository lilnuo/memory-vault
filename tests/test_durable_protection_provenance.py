"""Unit tests for durable memory write-protection, provenance tracking, and idempotency deduplication."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memory_vault import db as db_mod
from memory_vault.mcp_server import _handle_tool_call
from memory_vault.store import MemoryStore


class TestDurableProtectionProvenance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "vault.db"
        self.store = MemoryStore(db_path=self.db_path, auto_mirror=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_protection_blocks_ordinary_overwrite_and_allows_revision_bump(self) -> None:
        rec, action = self.store.save(
            category="decision",
            key="adr.sqlite_wal",
            title="Use SQLite WAL mode with BEGIN IMMEDIATE",
            content="All multi-process writes must acquire RESERVED lock via BEGIN IMMEDIATE.",
            evidence="file: memory_vault/db.py",
            protected=True,
            source_doc="docs/adr/003-sqlite-concurrency.md",
            revision="rev-1",
        )
        self.assertEqual(action, "created")
        self.assertTrue(rec["protected"])
        self.assertEqual(rec["source_doc"], "docs/adr/003-sqlite-concurrency.md")
        self.assertEqual(rec["revision"], "rev-1")

        # Ordinary conversation update without new revision is blocked
        blocked, b_action = self.store.save(
            category="decision",
            key="adr.sqlite_wal",
            title="Use SQLite WAL mode with BEGIN IMMEDIATE",
            content="Maybe switch to default deferred transactions.",
            evidence="chat: casual note",
        )
        self.assertEqual(b_action, "blocked_protected")
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["reason"], "protected_memory")

        # Same revision also blocked
        blocked_same, b_action2 = self.store.save(
            category="decision",
            key="adr.sqlite_wal",
            title="Use SQLite WAL mode with BEGIN IMMEDIATE",
            content="Same revision overwrite attempt.",
            evidence="file: memory_vault/db.py",
            source_doc="docs/adr/003-sqlite-concurrency.md",
            revision="rev-1",
        )
        self.assertEqual(b_action2, "blocked_protected")
        self.assertTrue(blocked_same["blocked"])

        # Submitting an explicit strictly new revision from the same source succeeds
        updated, u_action = self.store.save(
            category="decision",
            key="adr.sqlite_wal",
            title="Use SQLite WAL mode with BEGIN IMMEDIATE",
            content="All multi-process writes must use WAL + BEGIN IMMEDIATE + 15s busy_timeout.",
            evidence="file: memory_vault/db.py",
            source_doc="docs/adr/003-sqlite-concurrency.md",
            revision="rev-2",
        )
        self.assertEqual(u_action, "updated")
        self.assertEqual(updated["revision"], "rev-2")
        self.assertTrue(updated["protected"])
        self.assertEqual(updated["id"], rec["id"])

    def test_protected_guards_delete_archive_and_auto_archive(self) -> None:
        rec, _ = self.store.save(
            category="context",
            key="doc.sla",
            title="Production latency SLA",
            content="P99 recall latency must stay below 25ms.",
            importance=2,
            protected=True,
            source_doc="docs/sla.md",
            revision="v1",
        )

        with self.assertRaises(ValueError):
            self.store.delete(memory_id=rec["id"])

        with self.assertRaises(ValueError):
            self.store.archive(memory_id=rec["id"])

        # Auto-archive sweep must skip protected memories even if low importance & old
        future = datetime.now(timezone.utc) + timedelta(days=200)
        sweep = self.store.auto_archive_stale(low_importance_days=30, now_dt=future)
        self.assertNotIn(rec["id"], sweep["archived_ids"])

        # Explicit force=True delete succeeds
        deleted = self.store.delete(memory_id=rec["id"], force=True)
        self.assertIsNotNone(deleted)
        self.assertEqual(deleted["id"], rec["id"])

    def test_idempotency_key_deduplication(self) -> None:
        first, act1 = self.store.save(
            category="decision",
            key="adr.fts5",
            title="Use FTS5 multi-column index",
            content="Separate header_tokens and body_tokens for precision.",
            evidence="file: memory_vault/db.py",
            protected=True,
            source_doc="docs/adr/004-fts5.md",
            revision="sha-111",
            idempotency_key="etl:adr004:sha-111:0",
        )
        second, act2 = self.store.save(
            category="decision",
            key="adr.fts5",
            title="Use FTS5 multi-column index",
            content="Duplicate retry payload.",
            evidence="file: memory_vault/db.py",
            protected=True,
            source_doc="docs/adr/004-fts5.md",
            revision="sha-111",
            idempotency_key="etl:adr004:sha-111:0",
        )
        self.assertEqual(act1, "created")
        self.assertEqual(act2, "idempotent_hit")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["content"], first["content"])

    def test_bidirectional_provenance_query_by_source_and_mcp(self) -> None:
        self.store.save(
            category="decision",
            key="adr.one",
            title="Rule one from design doc",
            content="Always validate schema migrations idempotently.",
            evidence="file: memory_vault/db.py",
            protected=True,
            source_doc="docs/design.md",
            revision="r1",
        )
        self.store.save(
            category="pitfall",
            key="pit.two",
            title="Rule two from design doc",
            content="Never run PRAGMA journal_mode=WAL on every connection.",
            evidence="file: memory_vault/db.py",
            protected=True,
            source_doc="docs/design.md",
            revision="r2",
        )

        all_from_doc = self.store.query_by_source(source_doc="docs/design.md")
        self.assertEqual(len(all_from_doc), 2)

        r1_only = self.store.query_by_source(source_doc="docs/design.md", revision="r1")
        self.assertEqual(len(r1_only), 1)
        self.assertEqual(r1_only[0]["key"], "adr.one")

        # Verify MCP tool memory_list works end-to-end
        mcp_res = _handle_tool_call(
            self.store,
            "memory_list",
            {"source_doc": "docs/design.md", "revision": "r2"},
        )
        parsed = json.loads(mcp_res["content"][0]["text"])
        self.assertEqual(parsed["count"], 1)
        self.assertEqual(parsed["memories"][0]["key"], "pit.two")

    def test_legacy_v4_database_migrates_to_v5(self) -> None:
        legacy_db = Path(self._tmp.name) / "legacy_v4.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.execute(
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
                archived_at TEXT
            )
            """
        )
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()
        conn.close()

        migrated = MemoryStore(db_path=legacy_db, auto_mirror=False)
        with sqlite3.connect(str(legacy_db)) as c:
            c.row_factory = sqlite3.Row
            cols = {r["name"] for r in c.execute("PRAGMA table_info(memories)").fetchall()}
            uv = c.execute("PRAGMA user_version;").fetchone()[0]
        self.assertEqual(uv, db_mod.SCHEMA_VERSION)
        for expected in ("protected", "source_doc", "revision", "idempotency_key"):
            self.assertIn(expected, cols)

        rec, action = migrated.save(
            category="context",
            title="Post-migration protected entry",
            content="Verified after v4->v5 migration.",
            protected=True,
            source_doc="docs/migration.md",
            revision="v5",
        )
        self.assertEqual(action, "created")
        self.assertTrue(rec["protected"])


if __name__ == "__main__":
    unittest.main()
