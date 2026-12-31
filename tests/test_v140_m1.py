#!/usr/bin/env python3
"""Tests for Memory Vault v1.4.0 M1: evidence verification, similarity dedup, and auto-archive.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hooks import bg_collect  # noqa: E402
from lib.facets import assess_evidence, compute_text_similarity  # noqa: E402
from lib.store import MemoryStore  # noqa: E402
from server import mcp_server  # noqa: E402


class TempVaultMixin:
    def setUp(self):  # noqa: D401
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "vault" / "memories.db"
        self._env = mock.patch.dict(os.environ, {"MEMORY_VAULT_DB": str(self.db)})
        self._env.start()
        self.store = MemoryStore(db_path=self.db)

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class MigrationTests(unittest.TestCase):
    def test_v131_database_migrates_smoothly(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db))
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
                INSERT INTO memories(key, category, scope, title, content, importance, created_at, updated_at)
                VALUES ('legacy.one', 'pitfall', 'global', '旧库踩坑', '现象: 报错 | 根因: 缺少列', 4, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                """
            )
            conn.commit()
            conn.close()

            store = MemoryStore(db_path=db, auto_mirror=False)
            rows = store.get_many(keys=["legacy.one"], record_hits=False)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["evidence"], "")
            self.assertIsNone(rows[0]["archived_at"])

            # Archiving and restoring migrated row works cleanly.
            archived = store.archive(key="legacy.one")
            self.assertIsNotNone(archived["archived_at"])
            self.assertEqual(store.list_memories(), [])
            restored = store.unarchive(key="legacy.one")
            self.assertIsNone(restored["archived_at"])
            self.assertEqual(len(store.list_memories()), 1)


class EvidenceVerificationTests(TempVaultMixin, unittest.TestCase):
    def test_evidence_persisted_indexed_and_exported(self):
        mem, action = self.store.save(
            category="pitfall",
            key="pitfall.wal_lock",
            title="SQLite 并发写入报 database is locked",
            content="现象: OperationalError | 根因: 默认 rollback journal 并发锁冲突 | 避坑: 开启 WAL 模式",
            evidence="cmd: pytest tests/test_db.py | file: lib/store.py | err: sqlite3.OperationalError",
            importance=4,
        )
        self.assertEqual(action, "created")
        self.assertIn("pytest tests/test_db.py", mem["evidence"])

        # Updating without explicit evidence keeps existing anchor.
        updated, act2 = self.store.save(
            category="pitfall",
            key="pitfall.wal_lock",
            title="SQLite 并发写入报 database is locked",
            content="现象: OperationalError | 根因: 默认 journal 冲突 | 避坑: 开启 WAL + busy_timeout=5000",
            importance=4,
        )
        self.assertEqual(act2, "updated")
        self.assertIn("pytest tests/test_db.py", updated["evidence"])

        # FTS5 indexes evidence so searching by evidence command/file finds the memory.
        hits = self.store.search("test_db.py", record_hits=False)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["key"], "pitfall.wal_lock")

        # Markdown export includes the evidence blockquote.
        md, _ = self.store.export_markdown()
        self.assertIn("> Evidence:", md)
        self.assertIn("test_db.py", md)

    def test_secret_in_evidence_is_blocked(self):
        with self.assertRaises(ValueError):
            self.store.save(
                category="pitfall",
                title="API 调用失败",
                content="现象: 401 | 根因: token 错误",
                evidence="curl -H 'Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz123456'",
            )

    def test_ungrounded_pitfall_rejected_or_staged(self):
        # Vague speculative pitfall without command, file, error signature, or cause/fix
        ev = assess_evidence("pitfall", "这里可能不太稳", "感觉以后可能会出点小问题，记得多留意")
        self.assertFalse(ev["grounded"])

        res_rej, act_rej = self.store.save(
            category="pitfall",
            title="这里可能不太稳",
            content="感觉以后可能会出点小问题，记得多留意",
            evidence_policy="reject",
        )
        self.assertEqual(act_rej, "skipped")
        self.assertEqual(res_rej["reason"], "insufficient_evidence")
        self.assertEqual(self.store.list_memories(), [])

        res_stage, act_stage = self.store.save(
            category="decision",
            title="换个新方案",
            content="我觉得换一个写起来更爽",
            evidence_policy="stage",
            conversation_id="conv_stage_1",
        )
        self.assertEqual(act_stage, "staged")
        self.assertEqual(self.store.list_memories(), [])
        obs = self.store.list_observations(status="observing")
        self.assertEqual(len(obs), 1)
        self.assertIn("ungrounded-candidate", obs[0]["tags"])

    def test_bg_collect_populates_structured_evidence(self):
        tr = self.tmp / "pitfall_ev.jsonl"
        turn = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n跑一下脚本\n</USER_REQUEST>"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": None,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("python3 scripts/build.py")}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "exit_code": 1,
                "content": (
                    "Command exited with code 1.\n\nCommand output:\n"
                    'Traceback (most recent call last):\n  File "scripts/build.py", line 12, in <module>\n'
                    "ModuleNotFoundError: No module named 'yaml'"
                ),
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "content": None,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("python3 scripts/build.py --stdlib")}}],
            },
            {"step_index": 4, "type": "GENERIC", "exit_code": 0, "content": "Command exited with code 0.\nok"},
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "content": "根因是系统 Python 缺少 PyYAML 依赖，改用纯标准库参数 --stdlib 绕过。",
                "tool_calls": [],
            },
        ]
        tr.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in turn) + "\n", encoding="utf-8")
        counts = bg_collect.process_transcript({"conversationId": "c_ev", "transcriptPath": str(tr)})
        self.assertEqual(counts["saved"], 1)
        mems = self.store.list_memories(category="pitfall")
        self.assertEqual(len(mems), 1)
        self.assertIn("cmd: python3 scripts/build.py", mems[0]["evidence"])
        self.assertIn("file: scripts/build.py", mems[0]["evidence"])
        self.assertIn("ModuleNotFoundError", mems[0]["evidence"])


class SimilarityDedupTests(TempVaultMixin, unittest.TestCase):
    def test_similarity_distinguishes_paraphrase_from_distinct_same_domain(self):
        sim_dup = compute_text_similarity(
            "Docker Compose 5432 端口冲突",
            "本机 Homebrew Postgres 占用 5432 端口，容器映射改成 5433",
            "本地 Postgres 占用了 5432 导致 Docker Compose 端口冲突",
            "把 Docker Compose 的 Postgres 端口映射改为 5433 避开 5432 冲突",
        )
        sim_diff = compute_text_similarity(
            "Docker Compose 5432 端口冲突",
            "本机 Homebrew Postgres 占用 5432 端口，容器映射改成 5433",
            "Docker 容器 Cron 时区默认 UTC",
            "容器缺少 tzdata 与环境变量，需要设置 TZ=Asia/Shanghai",
        )
        self.assertGreaterEqual(sim_dup, 0.58)
        self.assertLess(sim_diff, 0.35)

    def test_save_on_similar_merge_and_conflict(self):
        first, act1 = self.store.save(
            category="pitfall",
            key="pitfall.docker_pg_port",
            title="Docker Compose 5432 端口冲突",
            content="现象: bind 5432 failed | 根因: 本机 Homebrew Postgres 占用 5432 | 避坑: 容器映射到 5433",
            evidence="cmd: docker compose up",
            tags=["docker", "postgres"],
            importance=4,
        )
        self.assertEqual(act1, "created")

        # Conflict mode refuses duplicate and surfaces candidate.
        conf, act_conf = self.store.save(
            category="pitfall",
            title="本地 Postgres 占用了 5432 导致 Docker Compose 端口冲突",
            content="现象: 5432 already in use | 根因: 本机 Postgres 占用了 5432 端口 | 避坑: 容器映射改为 5433",
            on_similar="conflict",
        )
        self.assertEqual(act_conf, "conflict")
        self.assertTrue(conf["conflict"])
        self.assertEqual(conf["similar"][0]["id"], first["id"])
        self.assertEqual(len(self.store.list_memories()), 1)

        # Merge mode updates existing row in place, preserves higher importance and merges evidence/tags.
        merged, act_merge = self.store.save(
            category="pitfall",
            title="本地 Postgres 占用了 5432 导致 Docker Compose 端口冲突",
            content="现象: 5432 already in use | 根因: 本机 Postgres 占用了 5432 端口 | 避坑: 容器映射改为 5433",
            evidence="err: Ports are not available: 5432",
            tags=["port-conflict"],
            importance=2,
            on_similar="merge",
        )
        self.assertEqual(act_merge, "merged")
        self.assertEqual(merged["id"], first["id"])
        self.assertEqual(merged["importance"], 4)  # never downgraded
        self.assertIn("port-conflict", merged["tags"])
        self.assertIn("docker compose up", merged["evidence"])
        self.assertIn("5432", merged["evidence"])
        self.assertEqual(len(self.store.list_memories()), 1)

    def test_observe_converges_non_canonical_free_text_paraphrases(self):
        # Neither sentence hits CANONICAL_FACETS, so both get obs.pref.<hash> keys.
        r1 = self.store.observe(
            facet_key="obs.pref.aaaa1111",
            category="preference",
            title="后端接口统一返回 JSON 格式不要返回 XML",
            content="观察到的潜在偏好：后端接口统一返回 JSON 格式不要返回 XML",
            conversation_id="dialog_1",
            sample="后端接口统一返回 JSON 格式不要返回 XML",
            tags=["observed"],
        )
        self.assertEqual(r1["action"], "observing")

        r2 = self.store.observe(
            facet_key="obs.pref.bbbb2222",
            category="preference",
            title="后端接口默认返回 JSON 格式别用 XML",
            content="观察到的潜在偏好：后端接口默认返回 JSON 格式别用 XML",
            conversation_id="dialog_2",
            sample="后端接口默认返回 JSON 格式别用 XML",
            tags=["observed"],
        )
        self.assertEqual(r2["action"], "promoted")
        self.assertEqual(r2["observation"]["evidence_count"], 2)
        mems = self.store.list_memories(category="preference")
        self.assertEqual(len(mems), 1)
        self.assertIn("JSON", mems[0]["content"])


class ArchiveTests(TempVaultMixin, unittest.TestCase):
    def _set_timestamps(self, memory_id: int, days_ago: int, hit_count: int = 0) -> None:
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE memories SET created_at = ?, updated_at = ?, last_accessed_at = NULL, hit_count = ? WHERE id = ?",
                (ts, ts, hit_count, memory_id),
            )

    def test_star5_is_exempt_from_manual_and_auto_archive(self):
        redline, _ = self.store.save(
            category="preference",
            key="pref.redline",
            title="核心红线",
            content="严禁提交明文密钥",
            importance=5,
        )
        self._set_timestamps(redline["id"], days_ago=365, hit_count=0)

        with self.assertRaises(ValueError):
            self.store.archive(memory_id=redline["id"])

        sweep = self.store.auto_archive_stale(auto_days=1, low_importance_days=1, mid_importance_days=1)
        self.assertEqual(sweep["archived_count"], 0)
        self.assertEqual(len(self.store.list_memories()), 1)

    def test_auto_archive_policy_recall_exclusion_restore_and_purge(self):
        m_auto_old, _ = self.store.save(
            category="pitfall", title="旧自动踩坑", content="现象: zxq_stale_token | 根因: test",
            tags=["auto-captured"], importance=2,
        )
        m_auto_hit, _ = self.store.save(
            category="pitfall", title="有命中的自动踩坑", content="现象: hit auto err | 根因: test",
            tags=["auto-captured"], importance=2,
        )
        m_low_old, _ = self.store.save(
            category="context", title="旧低星背景", content="过时的临时参考背景信息", importance=2,
        )
        m_mid_old, _ = self.store.save(
            category="pitfall", title="久未命中三星坑", content="现象: old mid err | 根因: test", importance=3,
        )
        m_star4_old, _ = self.store.save(
            category="decision", title="高价值四星决策", content="采用 WAL 模式避免并发锁冲突", importance=4,
        )

        self._set_timestamps(m_auto_old["id"], days_ago=40, hit_count=0)
        self._set_timestamps(m_auto_hit["id"], days_ago=40, hit_count=2)
        self._set_timestamps(m_low_old["id"], days_ago=70, hit_count=0)
        self._set_timestamps(m_mid_old["id"], days_ago=100, hit_count=0)
        self._set_timestamps(m_star4_old["id"], days_ago=200, hit_count=0)

        # Dry run previews without mutating.
        preview = self.store.auto_archive_stale(dry_run=True)
        self.assertEqual(set(preview["archived_ids"]), {m_auto_old["id"], m_low_old["id"], m_mid_old["id"]})
        self.assertEqual(self.store.stats()["archived_count"], 0)

        # Actual sweep archives only the 3 cold entries.
        res = self.store.auto_archive_stale(dry_run=False)
        self.assertEqual(set(res["archived_ids"]), {m_auto_old["id"], m_low_old["id"], m_mid_old["id"]})

        stats = self.store.stats()
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["archived_count"], 3)

        # Archived memories are excluded from normal search and startup bundle.
        self.assertEqual(self.store.search("zxq_stale_token", record_hits=False), [])
        self.assertEqual(len(self.store.search("zxq_stale_token", include_archived=True, record_hits=False)), 1)
        pinned, indexed = self.store.get_startup_bundle()
        active_ids = {m["id"] for m in pinned + indexed}
        self.assertNotIn(m_auto_old["id"], active_ids)
        self.assertIn(m_star4_old["id"], active_ids)

        # Restore brings it back to active recall.
        self.store.unarchive(memory_id=m_auto_old["id"])
        self.assertEqual(len(self.store.search("zxq_stale_token", record_hits=False)), 1)
        self.assertEqual(self.store.stats()["archived_count"], 2)

        # Purge permanently deletes remaining archived entries and optionally writes tombstones.
        purged = self.store.purge_archived(forget=True)
        self.assertEqual(purged["purged_count"], 2)
        self.assertEqual(self.store.stats()["archived_count"], 0)
        self.assertTrue(self.store.is_tombstoned("过时的临时参考背景信息"))

    def test_bg_collect_runs_daily_throttled_archive_sweep(self):
        old_auto, _ = self.store.save(
            category="pitfall",
            title="长期无命中自动坑",
            content="现象: stale err | 根因: test",
            tags=["auto-captured"],
            importance=2,
        )
        self._set_timestamps(old_auto["id"], days_ago=45, hit_count=0)

        tr = self.tmp / "sweep.jsonl"
        tr.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>继续</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "好的", "tool_calls": []}) + "\n",
            encoding="utf-8",
        )
        counts = bg_collect.process_transcript({"conversationId": "c_sw1", "transcriptPath": str(tr)})
        self.assertEqual(counts["archived"], 1)
        self.assertEqual(self.store.stats()["archived_count"], 1)
        self.assertIsNotNone(self.store.get_meta("last_archive_sweep_at"))

        # Second run immediately after is throttled (doesn't re-sweep within 24h).
        old_auto2, _ = self.store.save(
            category="pitfall",
            title="第二条长期无命中自动坑",
            content="现象: stale err 2 | 根因: test",
            tags=["auto-captured"],
            importance=2,
        )
        self._set_timestamps(old_auto2["id"], days_ago=45, hit_count=0)
        tr2 = self.tmp / "sweep2.jsonl"
        tr2.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>继续</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "好的", "tool_calls": []}) + "\n",
            encoding="utf-8",
        )
        counts2 = bg_collect.process_transcript({"conversationId": "c_sw2", "transcriptPath": str(tr2)})
        self.assertEqual(counts2["archived"], 0)
        self.assertEqual(self.store.stats()["archived_count"], 1)


class McpAndSidecarM1Tests(TempVaultMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        spec_path = REPO_ROOT / "sidecars" / "memory-vault" / "server.py"
        spec = importlib.util.spec_from_file_location("mv_sidecar_m1", spec_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.httpd = mod.create_server(port=0, token="", db_path=self.db)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def _req(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"} if method in ("POST", "DELETE") else {}
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_mcp_save_warns_on_missing_evidence_and_similarity(self):
        res1 = mcp_server._handle_tool_call(
            self.store,
            "memory_save",
            {
                "category": "pitfall",
                "title": "模糊提醒",
                "content": "下次注意一下别出问题",
            },
        )
        p1 = json.loads(res1["content"][0]["text"])
        self.assertIn("evidence_warning", p1)

        mcp_server._handle_tool_call(
            self.store,
            "memory_save",
            {
                "category": "preference",
                "key": "pref.json_api",
                "title": "后端接口统一返回 JSON 格式",
                "content": "所有 REST API 响应统一返回 JSON 格式，不使用 XML",
                "importance": 4,
            },
        )
        res2 = mcp_server._handle_tool_call(
            self.store,
            "memory_save",
            {
                "category": "preference",
                "title": "REST 接口默认返回 JSON 不要 XML",
                "content": "后端 REST API 响应一律返回 JSON 格式，避免使用 XML",
                "on_similar": "warn",
            },
        )
        p2 = json.loads(res2["content"][0]["text"])
        self.assertIn("similar_memories", p2)
        self.assertEqual(p2["similar_memories"][0]["key"], "pref.json_api")

    def test_mcp_archive_tool_flow(self):
        mem, _ = self.store.save(category="context", title="待归档条目", content="一些历史背景", importance=3)
        r_arch = mcp_server._handle_tool_call(self.store, "memory_archive", {"action": "archive", "id": mem["id"]})
        self.assertTrue(json.loads(r_arch["content"][0]["text"])["ok"])

        r_list = mcp_server._handle_tool_call(self.store, "memory_archive", {"action": "list"})
        self.assertEqual(json.loads(r_list["content"][0]["text"])["count"], 1)

        r_rest = mcp_server._handle_tool_call(self.store, "memory_archive", {"action": "restore", "id": mem["id"]})
        self.assertTrue(json.loads(r_rest["content"][0]["text"])["ok"])

        mcp_server._handle_tool_call(self.store, "memory_archive", {"action": "archive", "id": mem["id"]})
        r_purge = mcp_server._handle_tool_call(self.store, "memory_archive", {"action": "purge", "id": mem["id"]})
        self.assertEqual(json.loads(r_purge["content"][0]["text"])["purged_count"], 1)

    def test_sidecar_archive_and_evidence_endpoints(self):
        st_html, html = self._req("GET", "/")
        self.assertEqual(st_html, 200)
        self.assertIn(b"mv-archive-btn", html)

        st_add, raw = self._req(
            "POST",
            "/api/memories",
            {
                "category": "pitfall",
                "title": "Sidecar 测试踩坑",
                "content": "现象: EADDRINUSE | 根因: 端口占用 | 避坑: 换端口",
                "evidence": "cmd: npm run dev | err: EADDRINUSE",
                "importance": 3,
            },
        )
        self.assertEqual(st_add, 200)
        mid = json.loads(raw)["memory"]["id"]

        st_arch, _ = self._req("POST", f"/api/memories/{mid}/archive", {})
        self.assertEqual(st_arch, 200)

        st_list, raw_list = self._req("GET", "/api/archived")
        self.assertEqual(st_list, 200)
        self.assertEqual(len(json.loads(raw_list)["memories"]), 1)

        st_unarch, _ = self._req("POST", f"/api/memories/{mid}/unarchive", {})
        self.assertEqual(st_unarch, 200)

        # ★5 cannot be archived via API
        _, raw5 = self._req(
            "POST",
            "/api/memories",
            {"category": "preference", "title": "红线", "content": "不可归档", "importance": 5},
        )
        mid5 = json.loads(raw5)["memory"]["id"]
        st_err, _ = self._req("POST", f"/api/memories/{mid5}/archive", {})
        self.assertEqual(st_err, 400)

        # Sweep + purge endpoints respond cleanly
        st_sweep, _ = self._req("POST", "/api/archive/sweep", {"dry_run": True})
        self.assertEqual(st_sweep, 200)
        st_purge, _ = self._req("POST", "/api/archive/purge", {"forget": False})
        self.assertEqual(st_purge, 200)


if __name__ == "__main__":
    unittest.main()
