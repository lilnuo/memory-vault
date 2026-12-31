#!/usr/bin/env python3
"""Phase 1 P0 blocker regression tests (security, concurrency, Sidecar UI, path hygiene).

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from benchmarks.pitfall_suite import run_pitfall_suite  # noqa: E402
from memory_vault import mcp_server  # noqa: E402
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


class P0ExportPathWhitelistTests(TempVaultMixin, unittest.TestCase):
    def test_arbitrary_export_paths_are_rejected(self):
        self.store.save(category="preference", title="test rule", content="keep clean")

        # Direct store.export_markdown rejects ~/.zshrc and /tmp/evil.md
        for bad_path in ("~/.zshrc", "/tmp/evil.md"):
            with self.assertRaises(ValueError):
                self.store.export_markdown(output_path=Path(bad_path))
            with self.assertRaises(ValueError):
                mcp_server._handle_tool_call(
                    self.store,
                    "memory_export_markdown",
                    {"write_file": True, "output_path": bad_path},
                )

        # Passing scope="~" must not widen the whitelist to $HOME
        with self.assertRaises(ValueError):
            mcp_server._handle_tool_call(
                self.store,
                "memory_export_markdown",
                {"scope": str(Path.home()), "write_file": True, "output_path": "~/.zshrc"},
            )

        self.assertFalse(Path("/tmp/evil.md").exists())

    def test_whitelisted_vault_and_scope_paths_succeed(self):
        ws = self.tmp / "demo_repo"
        (ws / ".git").mkdir(parents=True)
        self.store.save(category="pitfall", title="repo pitfall", content="details", scope=str(ws))

        # Inside store.db_path.parent
        vault_out = self.db.parent / "backup.md"
        _, saved1 = self.store.export_markdown(output_path=vault_out)
        self.assertEqual(saved1, vault_out.resolve())
        self.assertTrue(vault_out.is_file())

        # Inside valid project scope directory
        scope_out = ws / "docs" / "MEMORIES.md"
        _, saved2 = self.store.export_markdown(scopes=[str(ws)], output_path=scope_out)
        self.assertEqual(saved2, scope_out.resolve())
        self.assertTrue(scope_out.is_file())


class P0MirrorAndConcurrencyTests(TempVaultMixin, unittest.TestCase):
    def test_export_and_mirror_include_all_250_memories_without_truncation(self):
        store = MemoryStore(db_path=self.db, auto_mirror=False)
        for i in range(250):
            store.save(
                category="context",
                key=f"ctx.item_{i:03d}",
                title=f"Memory Item {i:03d}",
                content=f"Body for memory item {i:03d}",
                importance=3,
            )
        md, saved = store.export_markdown(output_path=store.mirror_path)
        self.assertEqual(saved, store.mirror_path)
        self.assertIn("- Total memories: 250", md)
        self.assertIn("Memory Item 000", md)
        self.assertIn("Memory Item 249", md)
        disk_md = store.mirror_path.read_text(encoding="utf-8")
        self.assertEqual(disk_md.count("### #"), 250)

    def test_foreign_keys_pragma_enabled_on_connections(self):
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys;").fetchone()[0], 1)
        with self.store._connect(immediate=True) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys;").fetchone()[0], 1)

    def test_eight_processes_concurrent_observe_and_mirror_refresh(self):
        worker_code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
            "from memory_vault.store import MemoryStore; "
            "db = Path(sys.argv[1]); cid = sys.argv[2]; "
            "s = MemoryStore(db_path=db, auto_mirror=True); "
            "res = s.observe("
            "  facet_key='pref.concurrent_race', "
            "  category='preference', "
            "  title='并发观察收敛测试', "
            "  content='8个进程并发写入同一 facet_key 只应晋升出 1 条正式记忆', "
            "  conversation_id=cid, "
            "  sample=f'sample from {cid}', "
            "  promote_threshold=2, "
            "  importance=4"
            "); "
            "print(res['action'])"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, str(self.db), f"conv_{i}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(8)
        ]
        errors = []
        for p in procs:
            out, err = p.communicate(timeout=20)
            if p.returncode != 0:
                errors.append((p.returncode, out, err))
        self.assertEqual(errors, [], f"Concurrent worker failures: {errors}")

        mems = self.store.list_memories(category="preference", limit=50)
        self.assertEqual(len(mems), 1)
        self.assertEqual(mems[0]["key"], "pref.concurrent_race")

        obs = self.store.list_observations(status="all", limit=20)
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["status"], "promoted")
        self.assertEqual(obs[0]["promoted_memory_id"], mems[0]["id"])
        self.assertEqual(obs[0]["evidence_count"], 8)

        # Mirror exists and contains no leaked temp files
        self.assertTrue(self.store.mirror_path.is_file())
        leftover_tmp = list(self.db.parent.glob("MEMORIES.md.*.tmp"))
        self.assertEqual(leftover_tmp, [])


class P0SidecarEditAndErrorCodeTests(TempVaultMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        spec_path = REPO_ROOT / "sidecars" / "memory-vault" / "server.py"
        spec = importlib.util.spec_from_file_location("mv_sidecar_p0", spec_path)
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

    def _req(self, method, path, body=None, raw_body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"} if method in ("POST", "PUT", "DELETE") else {}
        payload = raw_body if raw_body is not None else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_edit_keyless_memory_updates_in_place_instead_of_creating_duplicate(self):
        st1, raw1 = self._req(
            "POST",
            "/api/memories",
            {
                "category": "preference",
                "title": "原标题无 key",
                "content": "初始正文",
                "importance": 4,
            },
        )
        self.assertEqual(st1, 200)
        m1 = json.loads(raw1)["memory"]
        self.assertIsNone(m1["key"])

        # Edit title via POST /api/memories passing id
        st2, raw2 = self._req(
            "POST",
            "/api/memories",
            {
                "id": m1["id"],
                "category": "preference",
                "title": "修改后的新标题",
                "content": "更新后的正文",
                "importance": 4,
            },
        )
        self.assertEqual(st2, 200)
        p2 = json.loads(raw2)
        self.assertEqual(p2["action"], "updated")
        self.assertEqual(p2["memory"]["id"], m1["id"])
        self.assertEqual(p2["memory"]["title"], "修改后的新标题")
        self.assertEqual(len(self.store.list_memories()), 1)

        # Also verify PUT /api/memories/<id>
        st3, raw3 = self._req(
            "PUT",
            f"/api/memories/{m1['id']}",
            {
                "category": "preference",
                "title": "PUT 再次修改标题",
                "content": "PUT 更新后的正文",
                "importance": 4,
            },
        )
        self.assertEqual(st3, 200)
        self.assertEqual(json.loads(raw3)["memory"]["id"], m1["id"])
        self.assertEqual(len(self.store.list_memories()), 1)

    def test_400_vs_500_error_codes_and_reqseq_guard(self):
        st_bad_json, _ = self._req("POST", "/api/memories", raw_body="{broken json")
        self.assertEqual(st_bad_json, 400)

        with mock.patch.object(self.httpd.store, "stats", side_effect=RuntimeError("unexpected disk failure")):
            st_500, raw_500 = self._req("GET", "/api/overview")
        self.assertEqual(st_500, 500)
        self.assertEqual(json.loads(raw_500)["error"], "Internal server error")

        st_html, html = self._req("GET", "/")
        self.assertEqual(st_html, 200)
        self.assertIn(b"/static/style.css", html)
        self.assertIn(b"/static/app.js", html)

        st_css, css = self._req("GET", "/static/style.css")
        self.assertEqual(st_css, 200)
        self.assertIn(b".mv-panel-shell", css)

        st_js, js = self._req("GET", "/static/app.js")
        self.assertEqual(st_js, 200)
        self.assertIn(b"reqSeq", js)
        self.assertIn(b"payload.id = state.editing.id", js)


class P0PathHygieneTests(unittest.TestCase):
    def test_mcp_config_and_pitfall_suite_contain_no_host_paths(self):
        cfg = (REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8")
        self.assertNotIn("/Users/", cfg)
        self.assertIn("./server/mcp_server.py", cfg)

        with tempfile.TemporaryDirectory() as tmp:
            res = run_pitfall_suite(Path(tmp))
            blob = json.dumps(res, ensure_ascii=False)
            self.assertNotIn("/var/folders", blob)
            self.assertNotIn("/Users/", blob)
            self.assertIn("<TMP>", blob)

        results_blob = (REPO_ROOT / "benchmarks" / "results.json").read_text(encoding="utf-8")
        self.assertNotIn("/var/folders", results_blob)
        self.assertNotIn("/Users/", results_blob)


if __name__ == "__main__":
    unittest.main()
