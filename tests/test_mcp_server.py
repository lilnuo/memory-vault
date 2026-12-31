#!/usr/bin/env python3
"""Tests for stdio MCP server: JSON-RPC protocol, all 10 tools, error handling, and stdout purity."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


class McpServerStdioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "vault" / "memories.db"

    def tearDown(self):
        self._tmp.cleanup()

    def _run_rpc(self, lines):
        raw_in = "\n".join(lines) + "\n"
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "server" / "mcp_server.py"), "--db", str(self.db)],
            input=raw_in,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        # Every single stdout line MUST be valid JSON-RPC (no stray print/log pollution).
        parsed = [json.loads(ln) for ln in out_lines]
        for msg in parsed:
            self.assertEqual(msg.get("jsonrpc"), "2.0")
        return parsed

    def test_full_mcp_tool_matrix_and_stdout_purity(self):
        ws = self.tmp / "repo"
        (ws / ".git").mkdir(parents=True)

        reqs = [
            "NOT VALID JSON LINE SHOULD BE LOGGED NOT PRINTED TO STDOUT",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}),
            json.dumps({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "memory_save",
                    "arguments": {
                        "category": "pitfall",
                        "key": "pitfall.mcp_test",
                        "title": "MCP 集成测试踩坑",
                        "content": "现象: stdout 混入日志 | 根因: 误用 print | 避坑: 统一写 RotatingFileHandler",
                        "evidence": "file: memory_vault/mcp_server.py",
                        "scope": str(ws),
                        "importance": 4,
                    },
                },
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "memory_search", "arguments": {"query": "RotatingFileHandler", "scope": str(ws)}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "memory_get", "arguments": {"keys": ["pitfall.mcp_test"]}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "memory_export_markdown", "arguments": {"output_path": "/tmp/evil.md", "write_file": True}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "memory_archive", "arguments": {"action": "archive", "key": "pitfall.mcp_test"}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "memory_archive", "arguments": {"action": "restore", "key": "pitfall.mcp_test"}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "memory_delete", "arguments": {"key": "pitfall.mcp_test", "forget": True}},
            }),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "unknown/method", "params": {}}),
        ]

        resps = {r["id"]: r for r in self._run_rpc(reqs)}
        self.assertEqual(len(resps), 11)
        self.assertEqual(resps[1]["result"]["serverInfo"]["name"], "memory-vault")
        self.assertEqual(len(resps[3]["result"]["tools"]), 10)
        self.assertEqual(json.loads(resps[4]["result"]["content"][0]["text"])["action"], "created")
        self.assertEqual(json.loads(resps[5]["result"]["content"][0]["text"])["count"], 1)
        self.assertEqual(json.loads(resps[6]["result"]["content"][0]["text"])["count"], 1)
        # Export to /tmp/evil.md must return isError=True
        self.assertTrue(resps[7]["result"]["isError"])
        self.assertIn("Refused to export", resps[7]["result"]["content"][0]["text"])
        self.assertTrue(json.loads(resps[8]["result"]["content"][0]["text"])["ok"])
        self.assertTrue(json.loads(resps[9]["result"]["content"][0]["text"])["ok"])
        self.assertTrue(json.loads(resps[10]["result"]["content"][0]["text"])["deleted"])
        self.assertEqual(resps[11]["error"]["code"], -32601)

        # Bad JSON line was recorded in JSONL log file
        log_file = self.db.parent / "memory-vault.log"
        self.assertTrue(log_file.is_file())
        self.assertIn("invalid_json_rpc", log_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
