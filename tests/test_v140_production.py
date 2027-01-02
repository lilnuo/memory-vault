#!/usr/bin/env python3
"""Production-grade tests for Memory Vault v1.4.0: hardening, anonymization, CLI, and stdio MCP E2E.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hooks import bg_collect  # noqa: E402
from memory_vault import __version__, cli as cli_mod  # noqa: E402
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


class ProductionHardeningTests(TempVaultMixin, unittest.TestCase):
    def test_star5_redline_content_protected_on_lower_priority_merge(self):
        red, _ = self.store.save(
            category="preference",
            key="pref.json_redline",
            title="后端接口统一返回 JSON 格式",
            content="核心红线：所有外部 REST API 响应统一返回 JSON 格式，禁止返回 XML。",
            importance=5,
        )
        merged, action = self.store.save(
            category="preference",
            title="REST 接口默认返回 JSON 格式不要 XML",
            content="这是一段非常长而且试图通过更长字数覆盖掉原本核心红线内容的低优先级改写：所有外部 REST API 响应统一返回 JSON 格式，禁止返回 XML，额外废话凑字数。",
            importance=3,
            on_similar="merge",
        )
        self.assertEqual(action, "merged")
        self.assertEqual(merged["id"], red["id"])
        self.assertEqual(merged["importance"], 5)
        self.assertEqual(merged["title"], red["title"])
        self.assertEqual(merged["content"], red["content"])

    def test_empty_fts_index_rebuilds_automatically_on_startup(self):
        self.store.save(
            category="pitfall",
            key="pitfall.fts_recover",
            title="FTS 自动重建验证",
            content="现象: unique_rebuild_sentinel_99 | 根因: FTS 表为空 | 避坑: 启动自动重建",
            importance=4,
        )
        with self.store._connect() as conn:
            conn.execute("DELETE FROM memories_fts")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0], 0)

        reopened = MemoryStore(db_path=self.db, auto_mirror=False)
        hits = reopened.search("unique_rebuild_sentinel_99", record_hits=False)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["key"], "pitfall.fts_recover")

    def test_bf01_explicit_remember_with_plugin_word_not_swallowed(self):
        tr = self.tmp / "bf01.jsonl"
        tr.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n记住：核心插件代码必须兼容 Python 3.9\n</USER_REQUEST>"}, ensure_ascii=False) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "收到。", "tool_calls": []}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        counts = bg_collect.process_transcript({"conversationId": "c_bf01", "transcriptPath": str(tr)})
        self.assertEqual(counts["saved"], 1)
        mems = self.store.list_memories(category="preference")
        self.assertTrue(any("Python 3.9" in m["content"] for m in mems))

    def test_runtime_report_is_strictly_anonymized(self):
        ws = self.tmp / "secret_project_alpha_repo"
        (ws / ".git").mkdir(parents=True)
        self.store.save(
            category="pitfall",
            key="pitfall.private_sentinel_key",
            title="PRIVATE_TITLE_SENTINEL_XYZ",
            content="PRIVATE_CONTENT_SENTINEL_XYZ 根因: 排查细节",
            evidence="cmd: PRIVATE_CMD_SENTINEL_XYZ",
            scope=str(ws),
            importance=4,
        )
        report = self.store.runtime_report()
        blob = json.dumps(report, ensure_ascii=False)
        self.assertTrue(report["anonymized"])
        self.assertEqual(report["memories"]["active_total"], 1)
        self.assertEqual(report["memories"]["distinct_project_scopes"], 1)
        self.assertEqual(report["provenance"]["pitfall_decision_evidence_coverage_pct"], 100.0)
        for forbidden in (
            "secret_project_alpha_repo",
            "private_sentinel_key",
            "PRIVATE_TITLE_SENTINEL_XYZ",
            "PRIVATE_CONTENT_SENTINEL_XYZ",
            "PRIVATE_CMD_SENTINEL_XYZ",
            str(self.db),
        ):
            self.assertNotIn(forbidden, blob)


class CliAndMcpE2ETests(TempVaultMixin, unittest.TestCase):
    def _run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_mod.main(["--db", str(self.db), *argv])
        return rc, buf.getvalue()

    def test_cli_full_lifecycle(self):
        rc, out = self._run_cli("doctor")
        self.assertEqual(rc, 0)
        diag = json.loads(out)
        self.assertTrue(diag["ok"])
        self.assertTrue(diag["fts5_ready"])
        self.assertTrue(diag["schema_v14_ready"])

        rc, out = self._run_cli(
            "save",
            "--category", "pitfall",
            "--key", "pitfall.cli_demo",
            "--title", "CLI 测试踩坑",
            "--content", "现象: cli_err_88 | 根因: 测试 | 避坑: 重试",
            "--evidence", "cmd: pytest tests/test_cli.py",
            "--importance", "3",
        )
        self.assertEqual(rc, 0)
        mid = json.loads(out)["memory"]["id"]

        rc, out = self._run_cli("search", "cli_err_88")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["count"], 1)

        rc, out = self._run_cli("archive", str(mid))
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["archived"])

        rc, out = self._run_cli("list", "--only-archived")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["count"], 1)

        rc, out = self._run_cli("restore", "pitfall.cli_demo")
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["restored"])

        rc, out = self._run_cli("stats", "--anonymized", "--format", "markdown")
        self.assertEqual(rc, 0)
        self.assertIn("Memory Vault 脱敏日常运行统计", out)
        self.assertNotIn("CLI 测试踩坑", out)

        rc, out = self._run_cli("client-config", "--client", "claude-code")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["mcpServers"]["memory-vault"]["command"], "memory-vault-mcp")

    def test_mcp_stdio_jsonrpc_e2e(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_save",
                    "arguments": {
                        "category": "decision",
                        "key": "decision.e2e_test",
                        "title": "Stdio E2E 决策",
                        "content": "采用零依赖 Python 标准库以保证跨环境 3 分钟内安装跑通。",
                        "evidence": "file: pyproject.toml",
                        "importance": 4,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_stats", "arguments": {"anonymized_report": True}},
            },
        ]
        stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "server" / "mcp_server.py"), "--db", str(self.db)],
            input=stdin_payload,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], __version__)
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertIn("memory_archive", tool_names)
        self.assertEqual(len(tool_names), 10)
        saved_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(saved_payload["action"], "created")
        stats_payload = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertTrue(stats_payload["anonymized"])
        self.assertEqual(stats_payload["memories"]["active_total"], 1)


if __name__ == "__main__":
    unittest.main()
