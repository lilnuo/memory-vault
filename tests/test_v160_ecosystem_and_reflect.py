"""Tests for Memory Vault v1.6.0: MCP resources, Claude Code adapter, mirror hash guard/sync-md, reflect, consolidate, and modularity."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memory_vault import MemoryStore, __version__  # noqa: E402
from memory_vault.reflect import (  # noqa: E402
    ReflectConfig,
    apply_reflected_items,
    reflect_config_from_env,
    reflect_turn,
    sanitize_transcript_for_reflect,
)


def _run_mcp(db_path: Path, requests: list) -> list:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "server" / "mcp_server.py"), "--db", str(db_path)],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


class TestV160EcosystemAndReflect(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "memories.db"
        self.store = MemoryStore(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mcp_resources_and_stdout_purity(self) -> None:
        repo = self.tmp_dir / "demo_proj"
        (repo / ".git").mkdir(parents=True)
        m_global, _ = self.store.save(
            category="preference",
            key="pref.test.style",
            title="Keep functions concise",
            content="Split modules cleanly below 700 lines.",
            scope="global",
            importance=5,
        )
        self.store.save(
            category="pitfall",
            key="pitfall.demo.port",
            title="Port 8088 collision",
            content="Symptom: bind failed | Fix: switch port.",
            evidence="cmd: start | err: EADDRINUSE 8088",
            scope=str(repo),
            importance=4,
        )

        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/templates/list", "params": {}},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "memory://index"}},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "memory://mirror"}},
            {"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "memory://stats"}},
            {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": f"memory://item/{m_global['id']}"}},
            {"jsonrpc": "2.0", "id": 8, "method": "resources/read", "params": {"uri": "memory://item/pref.test.style"}},
            {"jsonrpc": "2.0", "id": 9, "method": "resources/read", "params": {"uri": "memory://scope/global"}},
            {"jsonrpc": "2.0", "id": 10, "method": "resources/read", "params": {"uri": "memory://scope/demo_proj"}},
            {"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "memory://item/999999"}},
            {"jsonrpc": "2.0", "id": 12, "method": "resources/read", "params": {"uri": "memory://unknown/foo"}},
        ]
        resps = {r["id"]: r for r in _run_mcp(self.db_path, reqs)}

        self.assertEqual(resps[1]["result"]["serverInfo"]["version"], __version__)
        self.assertIn("resources", resps[1]["result"]["capabilities"])
        self.assertEqual(len(resps[2]["result"]["resources"]), 3)
        self.assertEqual(len(resps[3]["result"]["resourceTemplates"]), 2)
        self.assertIn("Keep functions concise", resps[4]["result"]["contents"][0]["text"])
        self.assertIn("# Memory Vault", resps[5]["result"]["contents"][0]["text"])
        stats_json = json.loads(resps[6]["result"]["contents"][0]["text"])
        self.assertEqual(stats_json["total"], 2)
        item_by_id = json.loads(resps[7]["result"]["contents"][0]["text"])
        self.assertEqual(item_by_id["key"], "pref.test.style")
        self.assertIn("evolution_chain", item_by_id)
        item_by_key = json.loads(resps[8]["result"]["contents"][0]["text"])
        self.assertEqual(item_by_key["id"], m_global["id"])
        self.assertIn("Keep functions concise", resps[9]["result"]["contents"][0]["text"])
        self.assertNotIn("Port 8088 collision", resps[9]["result"]["contents"][0]["text"])
        self.assertIn("Port 8088 collision", resps[10]["result"]["contents"][0]["text"])
        self.assertEqual(resps[11]["error"]["code"], -32002)
        self.assertEqual(resps[12]["error"]["code"], -32002)

    def test_mirror_hash_guard_and_sync_md(self) -> None:
        m_edit, _ = self.store.save(
            category="pitfall",
            key="pitfall.sync.test",
            title="Original pitfall title",
            content="Original pitfall body.",
            evidence="cmd: pytest | err: AssertionError",
            importance=3,
        )
        m_prot, _ = self.store.save(
            category="decision",
            key="dec.sync.prot",
            title="Protected ADR rule",
            content="Do not change via casual MD edit.",
            evidence="doc: ADR-001",
            protected=True,
            importance=4,
        )
        mirror = self.store.mirror_path
        self.assertTrue(mirror.is_file())
        self.assertEqual(self.store.get_meta("mirror_dirty"), "0")

        # Simulate manual user edit to MEMORIES.md.
        edited = (
            mirror.read_text(encoding="utf-8")
            .replace("Original pitfall title", "Edited pitfall title")
            .replace("Original pitfall body.", "Edited pitfall body details.")
        )
        mirror.write_text(edited, encoding="utf-8")

        # Subsequent DB write must preserve manual MEMORIES.md and write preview MEMORIES.vault.md.
        self.store.save(
            category="context",
            title="New background note",
            content="Triggered mirror refresh check.",
            importance=2,
        )
        self.assertEqual(self.store.get_meta("mirror_dirty"), "1")
        self.assertIn("Edited pitfall title", mirror.read_text(encoding="utf-8"))
        preview = mirror.with_name("MEMORIES.vault.md")
        self.assertTrue(preview.is_file())
        self.assertIn("New background note", preview.read_text(encoding="utf-8"))

        # dry-run reports changes without mutating DB.
        dry = self.store.sync_from_markdown(dry_run=True)
        self.assertEqual(dry["updated_count"], 1)
        self.assertFalse(dry["mirror_synced"])
        self.assertEqual(self.store.get_many(ids=[m_edit["id"]], record_hits=False)[0]["title"], "Original pitfall title")

        # Apply sync updates the edited row, clears mirror_dirty, and removes preview.
        applied = self.store.sync_from_markdown(dry_run=False)
        self.assertEqual(applied["updated_count"], 1)
        self.assertTrue(applied["mirror_synced"])
        self.assertEqual(self.store.get_meta("mirror_dirty"), "0")
        self.assertFalse(preview.exists())
        updated = self.store.get_many(ids=[m_edit["id"]], record_hits=False)[0]
        self.assertEqual(updated["title"], "Edited pitfall title")
        self.assertEqual(updated["content"], "Edited pitfall body details.")
        self.assertTrue(self.store.search("Edited pitfall body details", record_hits=False))

        # Secret and protected entries must be blocked unless force=True.
        bad_md = mirror.read_text(encoding="utf-8")
        bad_md = bad_md.replace("Edited pitfall body details.", "Leak key: sk-" + "A" * 32)
        bad_md = bad_md.replace("Do not change via casual MD edit.", "Tampered protected body.")
        mirror.write_text(bad_md, encoding="utf-8")

        blocked = self.store.sync_from_markdown(dry_run=False, force=False)
        self.assertEqual(blocked["updated_count"], 0)
        reasons = {b["id"]: b["reason"] for b in blocked["blocked"]}
        self.assertEqual(reasons[m_edit["id"]], "secret_detected")
        self.assertEqual(reasons[m_prot["id"]], "protected_memory")
        self.assertFalse(blocked["mirror_synced"])
        # Protected row remains intact.
        self.assertEqual(
            self.store.get_many(ids=[m_prot["id"]], record_hits=False)[0]["content"],
            "Do not change via casual MD edit.",
        )

    def test_reflect_default_off_sanitization_and_gates(self) -> None:
        self.assertIsNone(reflect_config_from_env({}))
        self.assertIsNone(reflect_config_from_env({"MEMORY_VAULT_REFLECT_PROVIDER": "openai_compat"}))

        ollama_cfg = reflect_config_from_env({"MEMORY_VAULT_REFLECT_PROVIDER": "ollama"})
        self.assertIsNotNone(ollama_cfg)
        self.assertEqual(ollama_cfg.provider, "ollama")

        oai_cfg = reflect_config_from_env(
            {
                "MEMORY_VAULT_REFLECT_PROVIDER": "openai_compat",
                "MEMORY_VAULT_REFLECT_URL": "https://example.invalid/v1/chat/completions",
                "MEMORY_VAULT_REFLECT_MODEL": "local-model",
            }
        )
        self.assertIsNotNone(oai_cfg)
        self.assertEqual(oai_cfg.model, "local-model")

        secret_tok = "sk-" + "Z" * 32
        turn = [
            {"type": "USER_INPUT", "content": f"<USER_REQUEST>Use token {secret_tok}\nPrefer pytest.</USER_REQUEST>"},
            {"type": "GENERIC", "exit_code": 1, "content": "error: timeout connecting to registry"},
            {"type": "PLANNER_RESPONSE", "content": "Root cause: proxy env missing; set HTTP_PROXY."},
        ]
        sanitized = sanitize_transcript_for_reflect(turn)
        self.assertNotIn(secret_tok, sanitized)
        self.assertIn("[REDACTED_SECRET]", sanitized)

        mock_payload = json.dumps(
            {
                "items": [
                    {
                        "category": "preference",
                        "facet_key": "pref.test.pytest",
                        "title": "Prefer pytest runner",
                        "content": "Run unit tests with pytest instead of nosetests.",
                        "confidence": 0.9,
                        "tags": ["python"],
                    },
                    {
                        "category": "pitfall",
                        "title": "Ungrounded pitfall",
                        "content": "Something broke randomly.",
                        "evidence": "",
                        "confidence": 0.92,
                    },
                    {
                        "category": "pitfall",
                        "title": "Low confidence pitfall",
                        "content": "Might be a flake.",
                        "evidence": "err: ETIMEOUT",
                        "confidence": 0.4,
                    },
                    {
                        "category": "pitfall",
                        "title": "Secret leak pitfall",
                        "content": f"Token {secret_tok} failed auth.",
                        "evidence": "err: 401",
                        "confidence": 0.95,
                    },
                    {
                        "category": "pitfall",
                        "title": "Registry timeout without proxy",
                        "content": "Symptom: timeout connecting to registry | Fix: set HTTP_PROXY.",
                        "evidence": "cmd: npm install | err: timeout connecting to registry",
                        "confidence": 0.88,
                        "tags": ["network"],
                    },
                ]
            }
        )
        cfg = ReflectConfig(provider="ollama", model="m", url="http://127.0.0.1:11434/api/chat")
        items = reflect_turn(turn, cfg, transport_fn=lambda _c, _m: f"```json\n{mock_payload}\n```")
        self.assertEqual(len(items), 5)

        res1 = apply_reflected_items(self.store, items, scope="global", conversation_id="conv-1")
        self.assertEqual(res1["observed"], 1)
        self.assertEqual(res1["promoted"], 0)
        self.assertEqual(res1["saved"], 1)
        self.assertEqual(res1["rejected"], 3)

        saved_pitfalls = self.store.list_memories(category="pitfall")
        self.assertEqual(len(saved_pitfalls), 1)
        self.assertEqual(saved_pitfalls[0]["importance"], 2)
        self.assertIn("auto-reflected", saved_pitfalls[0]["tags"])

        # Same preference in a second distinct conversation auto-promotes.
        res2 = apply_reflected_items(self.store, [items[0]], scope="global", conversation_id="conv-2")
        self.assertEqual(res2["promoted"], 1)

    def test_consolidate_merges_duplicates_and_protects_redlines(self) -> None:
        m_curated, _ = self.store.save(
            category="pitfall",
            title="SQLite WAL lock error under multi process writes",
            content="Use BEGIN IMMEDIATE and busy_timeout=15000 to avoid SQLite WAL database is locked errors under multi process writes.",
            evidence="err: database is locked",
            importance=4,
            tags=["sqlite"],
        )
        m_dup, _ = self.store.save(
            category="pitfall",
            key="auto.dup.wal",
            title="SQLite WAL lock error under multi process writes extra",
            content="Use BEGIN IMMEDIATE and busy_timeout=15000 to avoid SQLite WAL database is locked errors under multi process writes.",
            evidence="cmd: stress.py | err: locked",
            importance=2,
            tags=["auto-captured"],
        )
        # Protected vs unprotected near-duplicate: protected must never be degraded.
        m_prot, _ = self.store.save(
            category="decision",
            title="Keep zero runtime dependencies in core package",
            content="Keep zero runtime dependencies in pyproject.toml core package using Python stdlib only.",
            evidence="doc: ADR-core",
            protected=True,
            importance=4,
        )
        m_unprot, _ = self.store.save(
            category="decision",
            title="Keep zero runtime dependencies in core package copy",
            content="Keep zero runtime dependencies in pyproject.toml core package using Python stdlib only.",
            evidence="note: duplicate",
            importance=3,
        )
        self.assertNotEqual(m_curated["id"], m_dup["id"])
        self.assertNotEqual(m_prot["id"], m_unprot["id"])

        dry = self.store.consolidate(dry_run=True, similarity_threshold=0.72)
        self.assertEqual(dry["merged_count"], 2)
        # Nothing mutated during dry run.
        self.assertIsNone(self.store.get_many(ids=[m_dup["id"]], record_hits=False)[0]["superseded_by"])

        applied = self.store.consolidate(dry_run=False, similarity_threshold=0.72)
        self.assertEqual(applied["merged_count"], 2)
        dup_after = self.store.get_many(ids=[m_dup["id"]], record_hits=False)[0]
        self.assertEqual(dup_after["superseded_by"], m_curated["id"])
        self.assertIsNotNone(dup_after["valid_until"])
        unprot_after = self.store.get_many(ids=[m_unprot["id"]], record_hits=False)[0]
        self.assertEqual(unprot_after["superseded_by"], m_prot["id"])
        curated_after = self.store.get_many(ids=[m_curated["id"]], record_hits=False)[0]
        self.assertNotIn("auto-captured", curated_after["tags"])
        self.assertIn("cmd: stress.py", curated_after["evidence"])

    def test_claude_code_adapter_hooks_end_to_end(self) -> None:
        env = dict(os.environ)
        env["MEMORY_VAULT_DB"] = str(self.db_path)
        self.store.save(
            category="preference",
            key="pref.cc.redline",
            title="Always use stdlib only",
            content="Core runtime must have zero third-party dependencies.",
            importance=5,
        )
        self.store.save(
            category="pitfall",
            key="pitfall.cc.redis",
            title="Redis sentinel timeout in local docker",
            content="Symptom: redis sentinel connection timeout | Fix: expose port 26379.",
            evidence="err: sentinel timeout 26379",
            tags=["redis", "sentinel"],
            importance=4,
        )

        # 1. SessionStart emits hookSpecificOutput.additionalContext
        ss = subprocess.run(
            [sys.executable, str(ROOT / "adapters" / "claude-code" / "session_start.py")],
            input=json.dumps({"session_id": "s1", "cwd": str(self.tmp_dir)}),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        ss_out = json.loads(ss.stdout)
        self.assertEqual(ss_out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Always use stdlib only", ss_out["hookSpecificOutput"]["additionalContext"])

        # 2. UserPromptSubmit matches relevant memory, skips generic chatter, and deduplicates
        up_hit = subprocess.run(
            [sys.executable, str(ROOT / "adapters" / "claude-code" / "user_prompt_submit.py")],
            input=json.dumps({"session_id": "s1", "cwd": str(self.tmp_dir), "prompt": "redis sentinel connection timeout"}),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        up_hit_out = json.loads(up_hit.stdout)
        self.assertEqual(up_hit_out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("Redis sentinel timeout", up_hit_out["hookSpecificOutput"]["additionalContext"])

        up_dup = subprocess.run(
            [sys.executable, str(ROOT / "adapters" / "claude-code" / "user_prompt_submit.py")],
            input=json.dumps({"session_id": "s1", "cwd": str(self.tmp_dir), "prompt": "redis sentinel connection timeout"}),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(up_dup.stdout), {})

        up_chatter = subprocess.run(
            [sys.executable, str(ROOT / "adapters" / "claude-code" / "user_prompt_submit.py")],
            input=json.dumps({"session_id": "s1", "cwd": str(self.tmp_dir), "prompt": "好的，先继续吧"}),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(up_chatter.stdout), {})

        # 3. Stop hook short-circuits immediately when stop_hook_active=true
        stop_guard = subprocess.run(
            [sys.executable, str(ROOT / "adapters" / "claude-code" / "stop_collector.py")],
            input=json.dumps({"session_id": "s1", "stop_hook_active": True, "transcript_path": "/nonexistent.jsonl"}),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(stop_guard.stdout), {})

        # 4. bg_collect_claude parses Claude Code JSONL transcripts
        tr_path = self.tmp_dir / "claude_session.jsonl"
        records = [
            {"type": "user", "message": {"role": "user", "content": "记住以后一律用 ruff 做 lint 检查"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "收到。"}]}},
            {"type": "user", "message": {"role": "user", "content": "启动本地测试服务"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python3 srv.py"}}],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "is_error": True, "content": "OSError: address already in use 9099"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python3 srv.py --port 9100"}}],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "is_error": False, "content": "started"}],
                },
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "根因是端口 9099 被占用，改成监听 9100 后已启动。"}],
                },
            },
        ]
        tr_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

        cc_dir = str(ROOT / "adapters" / "claude-code")
        if cc_dir not in sys.path:
            sys.path.insert(0, cc_dir)
        old_env_db = os.environ.get("MEMORY_VAULT_DB")
        os.environ["MEMORY_VAULT_DB"] = str(self.db_path)
        try:
            import bg_collect_claude

            counts = bg_collect_claude.process_claude_transcript(
                {"session_id": "cc-1", "cwd": str(self.tmp_dir), "transcript_path": str(tr_path)}
            )
            self.assertGreaterEqual(counts["saved"], 2)
        finally:
            if old_env_db is None:
                os.environ.pop("MEMORY_VAULT_DB", None)
            else:
                os.environ["MEMORY_VAULT_DB"] = old_env_db

    def test_modularity_line_budgets_and_backcompat_exports(self) -> None:
        store_lines = len((ROOT / "memory_vault" / "store.py").read_text(encoding="utf-8").splitlines())
        db_lines = len((ROOT / "memory_vault" / "db.py").read_text(encoding="utf-8").splitlines())
        bg_lines = len(
            (ROOT / "adapters" / "antigravity" / "hooks" / "bg_collect.py").read_text(encoding="utf-8").splitlines()
        )
        self.assertLess(store_lines, 700, f"store.py too large: {store_lines}")
        self.assertLess(db_lines, 700, f"db.py too large: {db_lines}")
        self.assertLess(bg_lines, 700, f"bg_collect.py too large: {bg_lines}")

        # Verify backwards-compatible re-exports.
        from memory_vault import db as db_mod

        self.assertEqual(db_mod.SCHEMA_VERSION, 6)
        self.assertTrue(callable(db_mod.init_schema))
        self.assertTrue(callable(db_mod._is_schema_ready_readonly))

        ag_hooks = str(ROOT / "adapters" / "antigravity" / "hooks")
        if ag_hooks not in sys.path:
            sys.path.insert(0, ag_hooks)
        import bg_collect  # type: ignore

        for attr in (
            "_extract_pitfall",
            "_extract_pitfall_with_evidence",
            "_extract_error_snippet",
            "_distill_fix_note",
            "_extract_file_anchor",
            "_decode_tool_arg",
            "PITFALL_SIGNAL_RE",
            "AUTO_PITFALL_IMPORTANCE",
        ):
            self.assertTrue(hasattr(bg_collect, attr), f"missing re-export: {attr}")

    def test_pyproject_toml_structure_valid(self) -> None:
        raw = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        # Structural check for Python 3.9/3.10 where tomllib is absent.
        proj_idx = raw.index("[project]")
        opt_idx = raw.index("[project.optional-dependencies]")
        cls_idx = raw.index("classifiers = [")
        self.assertGreater(cls_idx, proj_idx)
        self.assertLess(cls_idx, opt_idx, "classifiers must appear under [project], not [project.optional-dependencies]")

        if sys.version_info >= (3, 11):
            import tomllib

            data = tomllib.loads(raw)
            self.assertEqual(data["project"]["dependencies"], [])
            self.assertIn("classifiers", data["project"])
            self.assertEqual(list(data["project"]["optional-dependencies"].keys()), ["semantic"])


if __name__ == "__main__":
    unittest.main()
