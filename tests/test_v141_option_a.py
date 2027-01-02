#!/usr/bin/env python3
"""Regression tests for Memory Vault v1.4.1 (Option A):
- Read-only `init_schema()` fast path (zero write lock on steady-state startups)
- Lock-upgrade-safe `record_hits` and `get_many(include_archived=False)`
- Multi-repo parent workspace scope inference (`bg_collect._infer_turn_scope`) and downward query discovery
- Modularized store architecture (`observations`, `archive`, `mirror`, slim `store.py`)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hooks import bg_collect  # noqa: E402
from memory_vault import archive, mirror, observations  # noqa: E402
from memory_vault.store import MemoryStore  # noqa: E402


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


class StartupFastPathTests(TempVaultMixin, unittest.TestCase):
    def test_init_schema_succeeds_while_exclusive_write_lock_is_held(self):
        self.store.save(
            category="pitfall",
            key="pitfall.lock_check",
            title="WAL fast path test",
            content="现象: busy test | 根因: 启动抢写锁 | 避坑: 只读检查",
            importance=4,
        )
        lock_conn = sqlite3.connect(str(self.db), timeout=1.0, isolation_level=None)
        try:
            lock_conn.execute("BEGIN IMMEDIATE;")
            # If init_schema tried PRAGMA journal_mode=WAL or BEGIN IMMEDIATE, this would block 15s and raise.
            reopened = MemoryStore(db_path=self.db, auto_mirror=False)
            hits = reopened.search("fast path", record_hits=False)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["key"], "pitfall.lock_check")
        finally:
            try:
                lock_conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            lock_conn.close()

    def test_fast_path_still_detects_empty_fts_and_rebuilds(self):
        self.store.save(
            category="pitfall",
            key="pitfall.fts_empty_fast",
            title="Empty FTS check",
            content="现象: fts_empty_sentinel_42 | 根因: FTS 清空 | 避坑: 启动回退重建",
            importance=4,
        )
        with self.store._connect(immediate=True) as conn:
            conn.execute("DELETE FROM memories_fts")
        reopened = MemoryStore(db_path=self.db, auto_mirror=False)
        hits = reopened.search("fts_empty_sentinel_42", record_hits=False)
        self.assertEqual(len(hits), 1)


class HitRecordingAndArchiveFilterTests(TempVaultMixin, unittest.TestCase):
    def test_search_and_get_many_record_hits_cleanly_and_filter_archived(self):
        active, _ = self.store.save(
            category="pitfall",
            key="pitfall.hit_active",
            title="Active hit counter",
            content="现象: hit_counter_token_abc | 根因: 测试计数 | 避坑: 独立写事务",
            importance=4,
        )
        arch, _ = self.store.save(
            category="pitfall",
            key="pitfall.hit_archived",
            title="Archived entry",
            content="现象: hit_counter_token_abc | 根因: 归档过滤 | 避坑: include_archived",
            importance=3,
        )
        self.store.archive(memory_id=arch["id"])

        hits = self.store.search("hit_counter_token_abc", record_hits=True)
        self.assertEqual([h["id"] for h in hits], [active["id"]])
        after_search = self.store.get_many(ids=[active["id"]], record_hits=False)[0]
        self.assertEqual(after_search["hit_count"], 1)

        fetched_with_arch = self.store.get_many(ids=[active["id"], arch["id"]], record_hits=True, include_archived=True)
        self.assertEqual(len(fetched_with_arch), 2)
        fetched_no_arch = self.store.get_many(ids=[active["id"], arch["id"]], record_hits=False, include_archived=False)
        self.assertEqual([r["id"] for r in fetched_no_arch], [active["id"]])

        after_get = self.store.get_many(ids=[active["id"]], record_hits=False)[0]
        self.assertEqual(after_get["hit_count"], 2)


class MultiRepoParentScopeTests(TempVaultMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.tmp / "workspace"
        self.repo_a = self.workspace / "repo_a"
        self.repo_b = self.workspace / "repo_b"
        self.outside_repo = self.tmp / "other_dir" / "repo_c"
        for repo in (self.repo_a, self.repo_b, self.outside_repo):
            (repo / ".git").mkdir(parents=True)
        (self.repo_b / "app.py").write_text("print('ok')\n", encoding="utf-8")

    def test_bg_collect_infers_child_repo_scope_from_cd_and_file_anchor(self):
        turn_cd = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n跑测试\n</USER_REQUEST>"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": None,
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("cd repo_a && pytest tests/")}}],
            },
        ]
        inferred_cd = bg_collect._infer_turn_scope(
            turn_cd,
            str(self.workspace),
            failed_cmd="cd repo_a && pytest tests/",
            file_anchor="",
        )
        self.assertEqual(inferred_cd, str(self.repo_a))

        inferred_file = bg_collect._infer_turn_scope(
            [],
            str(self.workspace),
            failed_cmd="python3 app.py",
            file_anchor="repo_b/app.py",
        )
        self.assertEqual(inferred_file, str(self.repo_b))

        # Ambiguous turn touching two repos falls back to parent workspace scope.
        turn_both = [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": None,
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": json.dumps("cd repo_a && ls")}},
                    {"name": "run_command", "args": {"CommandLine": json.dumps("cd repo_b && ls")}},
                ],
            }
        ]
        self.assertEqual(bg_collect._infer_turn_scope(turn_both, str(self.workspace)), str(self.workspace))

    def test_parent_workspace_queries_child_repos_without_leaking_outside_or_siblings(self):
        self.store.save(
            category="pitfall",
            key="pitfall.repo_a",
            title="Repo A alpha_sentinel",
            content="现象: alpha_sentinel | 根因: repo_a 测试 | 避坑: local",
            scope=str(self.repo_a),
            importance=4,
        )
        self.store.save(
            category="pitfall",
            key="pitfall.repo_b",
            title="Repo B alpha_sentinel",
            content="现象: alpha_sentinel | 根因: repo_b 测试 | 避坑: local",
            scope=str(self.repo_b),
            importance=4,
        )
        self.store.save(
            category="pitfall",
            key="pitfall.repo_c",
            title="Repo C alpha_sentinel",
            content="现象: alpha_sentinel | 根因: repo_c 外部仓库 | 避坑: isolated",
            scope=str(self.outside_repo),
            importance=4,
        )

        parent_hits = self.store.search(
            "alpha_sentinel",
            scopes=[str(self.workspace)],
            include_global=True,
            include_child_scopes=True,
            record_hits=False,
        )
        self.assertEqual(
            {h["key"] for h in parent_hits},
            {"pitfall.repo_a", "pitfall.repo_b"},
        )

        # Sibling Git repo must NEVER cross-contaminate another Git repo even with include_child_scopes=True.
        repo_a_hits = self.store.search(
            "alpha_sentinel",
            scopes=[str(self.repo_a)],
            include_global=True,
            include_child_scopes=True,
            record_hits=False,
        )
        self.assertEqual([h["key"] for h in repo_a_hits], ["pitfall.repo_a"])

        # Child repo prefix matching with LIKE escape must not break on underscores in directory names.
        underscore_parent = self.tmp / "parent_dir"
        underscore_repo = underscore_parent / "sub_repo"
        sibling_trap = self.tmp / "parentXdir" / "sub_repo"
        (underscore_repo / ".git").mkdir(parents=True)
        (sibling_trap / ".git").mkdir(parents=True)
        self.store.save(
            category="pitfall",
            key="pitfall.underscore_ok",
            title="Underscore ok beta_sentinel",
            content="现象: beta_sentinel | 根因: under | 避坑: ok",
            scope=str(underscore_repo),
            importance=4,
        )
        self.store.save(
            category="pitfall",
            key="pitfall.underscore_trap",
            title="Underscore trap beta_sentinel",
            content="现象: beta_sentinel | 根因: trap | 避坑: nope",
            scope=str(sibling_trap),
            importance=4,
        )
        u_hits = self.store.search(
            "beta_sentinel",
            scopes=[str(underscore_parent)],
            include_global=False,
            include_child_scopes=True,
            record_hits=False,
        )
        self.assertEqual([h["key"] for h in u_hits], ["pitfall.underscore_ok"])


class ModularizationTests(unittest.TestCase):
    def test_split_modules_import_and_store_facade_stays_slim(self):
        self.assertTrue(callable(observations.observe_in_conn))
        self.assertTrue(callable(archive.auto_archive_stale_in_conn))
        self.assertTrue(callable(mirror.export_markdown))
        store_lines = len((REPO_ROOT / "memory_vault" / "store.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(store_lines, 700)


class PreInvocationBigramGatingTests(TempVaultMixin, unittest.TestCase):
    def test_transitional_bigrams_and_generic_plan_word_do_not_trigger_recall(self):
        from adapters.antigravity.hooks import pre_invocation

        self.store.save(
            category="decision",
            key="decision.unrelated_child",
            title="其他仓库定调：仅给修改方案",
            content="先经真实项目打磨后再定正式版。",
            importance=4,
        )
        hits = self.store.search(
            "先a，然后重扫，然后再说方案",
            drop_stopwords=True,
            record_hits=False,
        )
        relevant = [h for h in hits if pre_invocation._is_contextually_relevant(h)]
        self.assertEqual(relevant, [])


if __name__ == "__main__":
    unittest.main()
