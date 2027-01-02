#!/usr/bin/env python3
"""Regression tests for Memory Vault v1.3.1 fixes (stdlib unittest, Python 3.9+).

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import gc
import json
import os
import sys
import tempfile
import threading
import unittest
import warnings
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hooks import bg_collect  # noqa: E402
from lib import store as store_mod  # noqa: E402
from lib.store import MemoryStore  # noqa: E402


def _tool_step(idx, cmd):
    return {
        "step_index": idx,
        "type": "PLANNER_RESPONSE",
        "content": None,
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}],
    }


def _result_step(idx, code, output):
    return {
        "step_index": idx,
        "type": "GENERIC",
        "exit_code": code,
        "content": f"Created At: x\nCompleted At: y\nCommand exited with code {code}.\n\nCommand output:\n{output}",
    }


def _user_step(idx, text):
    return {"step_index": idx, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}


def _reply_step(idx, text):
    return {"step_index": idx, "type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}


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


class ScopeTests(TempVaultMixin, unittest.TestCase):
    def test_stray_home_git_is_not_a_project_root(self):
        home = self.tmp / "home"
        project = home / "Desktop" / "game"
        project.mkdir(parents=True)
        (home / ".git").mkdir()
        with mock.patch.object(store_mod, "_home_dir", return_value=home):
            self.assertEqual(store_mod.resolve_git_root(project), project)
            self.assertNotEqual(store_mod.normalize_scope(str(project)), str(home))

    def test_real_repo_below_home_still_resolves(self):
        home = self.tmp / "home"
        repo = home / "code" / "repo"
        (repo / "src" / "pkg").mkdir(parents=True)
        (repo / ".git").mkdir()
        with mock.patch.object(store_mod, "_home_dir", return_value=home):
            self.assertEqual(store_mod.resolve_git_root(repo / "src" / "pkg"), repo)

    def test_home_scoped_rows_migrate_to_global(self):
        home = self.tmp / "home"
        home.mkdir()
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO memories(key, category, scope, title, content, created_at, updated_at) "
                "VALUES ('k', 'pitfall', ?, 't', 'c', 'x', 'x')",
                (str(home),),
            )
        with mock.patch.object(store_mod, "_home_dir", return_value=home):
            MemoryStore(db_path=self.db)
        self.assertEqual(self.store.get_many(keys=["k"], record_hits=False)[0]["scope"], "global")


class ConnectionTests(TempVaultMixin, unittest.TestCase):
    def test_connections_are_closed(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for i in range(20):
                self.store.save(category="pitfall", title=f"t{i}", content=f"c{i}")
                self.store.search(f"t{i}", record_hits=False)
            gc.collect()
        leaked = [w for w in caught if issubclass(w.category, ResourceWarning) and "sqlite3" in str(w.message)]
        self.assertEqual(leaked, [])

    def test_rollback_on_error(self):
        with self.assertRaises(RuntimeError):
            with self.store._connect() as conn:
                conn.execute(
                    "INSERT INTO tombstones(hash, preview, created_at) VALUES ('h', 'p', 'x')"
                )
                raise RuntimeError("boom")
        self.assertEqual(self.store.list_tombstones(), [])


class StartupBundleTests(TempVaultMixin, unittest.TestCase):
    def test_project_star3_auto_never_outranks_global_star4(self):
        ws = self.tmp / "repo"
        (ws / ".git").mkdir(parents=True)
        self.store.save(category="pitfall", title="global four", content="x", importance=4)
        self.store.save(
            category="pitfall", title="project auto three", content="y", scope=str(ws),
            importance=3, tags=["auto-captured"],
        )
        self.store.save(category="pitfall", title="project curated three", content="z", scope=str(ws), importance=3)
        _, indexed = self.store.get_startup_bundle(scopes=[str(ws)])
        titles = [m["title"] for m in indexed]
        self.assertNotIn("project auto three", titles)
        self.assertLess(titles.index("global four"), titles.index("project curated three"))

    def test_global_star5_survives_many_project_rows(self):
        ws = self.tmp / "repo"
        (ws / ".git").mkdir(parents=True)
        for i in range(80):
            self.store.save(category="pitfall", title=f"p{i}", content="x", scope=str(ws), importance=4)
        self.store.save(category="preference", title="redline", content="x", importance=5)
        pinned, _ = self.store.get_startup_bundle(scopes=[str(ws)])
        self.assertEqual([m["title"] for m in pinned], ["redline"])


class PitfallExtractionTests(unittest.TestCase):
    def test_chatter_reply_without_cause_is_rejected(self):
        turn = [
            _user_step(0, "跑一下"),
            _tool_step(1, "python3 x.py"),
            _result_step(2, 1, "SyntaxError: invalid syntax"),
            _tool_step(3, "python3 y.py"),
            _result_step(4, 0, "ok"),
            _reply_step(5, "全撸完了。**v1.2.0** 已经全部合入并通过了测试，版本也更新了。"),
        ]
        self.assertIsNone(bg_collect._extract_pitfall(turn))

    def test_cause_sentence_is_distilled(self):
        turn = [
            _user_step(0, "推一下"),
            _tool_step(1, "git push"),
            _result_step(2, 128, "fatal: failed to get: -25320"),
            _tool_step(3, "GIT_SSH_COMMAND='ssh -i k' git push"),
            _result_step(4, 0, "done"),
            _reply_step(
                5,
                "搞定了，老哥。\n\n根因是 HTTPS remote 走 macOS 钥匙串，非交互终端拿不到凭据。"
                "解决办法：改用 SSH remote 并显式指定 id_ed25519。\n\n```bash\ngit push\n```",
            ),
        ]
        res = bg_collect._extract_pitfall(turn)
        self.assertIsNotNone(res)
        _key, _title, content, snippet = res
        self.assertEqual(snippet, "fatal: failed to get: -25320")
        self.assertIn("根因是 HTTPS remote", content)
        self.assertNotIn("搞定了", content)

    def test_grep_and_diff_exit1_are_not_failures(self):
        for cmd in ("grep -n foo bar.txt", "cd x && diff -rq a b", "rg pattern"):
            turn = [
                _tool_step(1, cmd),
                _result_step(2, 1, "Only in a: file not found"),
                _tool_step(3, "true"),
                _result_step(4, 0, "ok"),
                _reply_step(5, "根因是路径写错了，已经修复。"),
            ]
            self.assertIsNone(bg_collect._extract_pitfall(turn), cmd)

    def test_traceback_uses_final_exception_line(self):
        out = 'Traceback (most recent call last):\n  File "a.py", line 3, in <module>\n    import yaml\nModuleNotFoundError: No module named \'yaml\''
        self.assertEqual(bg_collect._extract_error_snippet(out), "ModuleNotFoundError: No module named 'yaml'")

    def test_no_error_line_means_no_pitfall(self):
        turn = [
            _tool_step(1, "make"),
            _result_step(2, 2, "building...\n42 objects"),
            _tool_step(3, "make again"),
            _result_step(4, 0, "ok"),
            _reply_step(5, "根因是缓存脏了，清掉就解决了。"),
        ]
        self.assertIsNone(bg_collect._extract_pitfall(turn))


class CollectorTests(TempVaultMixin, unittest.TestCase):
    def _write(self, path, entries, trailing_partial=""):
        with path.open("a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
            fh.write(trailing_partial)

    def _turn(
        self,
        base,
        err="Error: EADDRINUSE: address already in use :::5173",
        reply="根因是 5173 端口被旧进程占用，改用 5174 端口解决。",
    ):
        return [
            _user_step(base, "起一下服务"),
            _tool_step(base + 1, "npm run dev"),
            _result_step(base + 2, 1, err),
            _tool_step(base + 3, "npm run dev -- --port 5174"),
            _result_step(base + 4, 0, "ready"),
            _reply_step(base + 5, reply),
        ]

    def test_auto_pitfall_saved_as_low_priority(self):
        tr = self.tmp / "t.jsonl"
        self._write(tr, self._turn(0))
        counts = bg_collect.process_transcript({"conversationId": "c1", "transcriptPath": str(tr), "workspacePaths": []})
        self.assertEqual(counts["saved"], 1)
        mems = self.store.list_memories(category="pitfall")
        self.assertEqual(mems[0]["importance"], bg_collect.AUTO_PITFALL_IMPORTANCE)
        self.assertIn("auto-captured", mems[0]["tags"])

    def test_partial_trailing_line_is_not_lost(self):
        tr = self.tmp / "t.jsonl"
        turn = self._turn(0)
        last = json.dumps(turn[-1], ensure_ascii=False)
        self._write(tr, turn[:-1], trailing_partial=last[:20])
        bg_collect.process_transcript({"conversationId": "c2", "transcriptPath": str(tr)})
        self.assertEqual(self.store.list_memories(category="pitfall"), [])
        # Writer finishes the line; next run must see the whole reply.
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(last[20:] + "\n")
        bg_collect.process_transcript({"conversationId": "c2", "transcriptPath": str(tr)})
        self.assertEqual(len(self.store.list_memories(category="pitfall")), 1)

    def test_turn_without_final_reply_is_deferred(self):
        tr = self.tmp / "t.jsonl"
        turn = self._turn(0)
        self._write(tr, turn[:-1])  # Stop fired before the final reply was flushed
        bg_collect.process_transcript({"conversationId": "c7", "transcriptPath": str(tr)})
        self.assertEqual(self.store.list_memories(category="pitfall"), [])
        self._write(tr, turn[-1:])
        bg_collect.process_transcript({"conversationId": "c7", "transcriptPath": str(tr)})
        self.assertEqual(len(self.store.list_memories(category="pitfall")), 1)

    def test_capped_run_defers_last_turn(self):
        tr = self.tmp / "t.jsonl"
        turn2 = self._turn(
            10,
            err="ModuleNotFoundError: No module named 'yaml'",
            reply="根因是系统 Python 没装 PyYAML，改用纯标准库绕过依赖。",
        )
        self._write(tr, self._turn(0) + turn2)
        size_first = len("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in self._turn(0)).encode())
        with mock.patch.object(bg_collect, "MAX_TRANSCRIPT_BYTES_PER_RUN", size_first + 10):
            bg_collect.process_transcript({"conversationId": "c3", "transcriptPath": str(tr)})
        state = json.loads((self.db.parent / "collector_state.json").read_text())
        self.assertEqual(state["c3"]["byte_offset"], size_first)
        bg_collect.process_transcript({"conversationId": "c3", "transcriptPath": str(tr)})
        self.assertEqual(len(self.store.list_memories(category="pitfall")), 2)

    def test_curated_pitfall_blocks_duplicate_capture(self):
        self.store.save(
            category="pitfall",
            key="pitfall.vite_port",
            title="Vite 端口占用",
            content="现象: Error: EADDRINUSE: address already in use :::5173 | 根因: 旧进程未退出",
            importance=4,
        )
        tr = self.tmp / "t.jsonl"
        self._write(tr, self._turn(0))
        counts = bg_collect.process_transcript({"conversationId": "c4", "transcriptPath": str(tr)})
        self.assertEqual(counts["saved"], 0)

    def test_existing_auto_key_is_not_overwritten(self):
        tr = self.tmp / "t.jsonl"
        self._write(tr, self._turn(0))
        bg_collect.process_transcript({"conversationId": "c5", "transcriptPath": str(tr)})
        mem = self.store.list_memories(category="pitfall")[0]
        self.store.promote(memory_id=mem["id"], importance=4)
        tr2 = self.tmp / "t2.jsonl"
        self._write(tr2, self._turn(0))
        bg_collect.process_transcript({"conversationId": "c6", "transcriptPath": str(tr2)})
        after = self.store.get_many(ids=[mem["id"]], record_hits=False)[0]
        self.assertEqual(after["importance"], 4)
        self.assertNotIn("auto-captured", after["tags"])


class McpExportTests(TempVaultMixin, unittest.TestCase):
    def test_scoped_export_does_not_clobber_mirror(self):
        from server import mcp_server

        ws = self.tmp / "repo"
        (ws / ".git").mkdir(parents=True)
        self.store.save(category="pitfall", title="global one", content="g")
        self.store.save(category="pitfall", title="project one", content="p", scope=str(ws))
        mcp_server._handle_tool_call(self.store, "memory_export_markdown", {"scope": str(ws), "include_global": False})
        mirror = self.store.mirror_path.read_text(encoding="utf-8")
        self.assertIn("global one", mirror)
        self.assertIn("project one", mirror)


class SidecarSecurityTests(TempVaultMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(REPO_ROOT / "sidecars" / "memory-vault"))

        spec_path = REPO_ROOT / "sidecars" / "memory-vault" / "server.py"
        import importlib.util

        spec = importlib.util.spec_from_file_location("mv_sidecar", spec_path)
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

    def _req(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_dns_rebinding_host_rejected(self):
        status, _ = self._req("GET", "/", headers={"Host": "evil.example:1234"})
        self.assertEqual(status, 403)
        status, _ = self._req("GET", "/", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_simple_cross_site_post_rejected(self):
        body = json.dumps({"category": "preference", "title": "pwned", "content": "x"})
        status, _ = self._req("POST", "/api/memories", body=body, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, _ = self._req("POST", "/api/memories", body=body, headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
