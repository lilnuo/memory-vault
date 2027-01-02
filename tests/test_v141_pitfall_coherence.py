#!/usr/bin/env python3
"""Regression tests for real-world auto-pitfall coherence & transcript step-binding bugs.

Covers all 5 dogfooding failure modes observed on real multi-step transcripts:
1. Long multi-step turn where an intermediate failure is paired with unrelated feature-summary bullets.
2. Ephemeral inline one-liner (`python3 -c` / heredoc / `node -e`) SyntaxError / NameError typos.
3. Tool-call FIFO drift when a `run_command` becomes backgrounded (`RUNNING`) or `INVALID` without `exit_code`.
4. Multi-failure turn selecting the explained failure and dropping unrelated earlier summary bullets.
5. Clean file-anchor extraction (no `<string>`, no Python stdlib paths, no clipped leading `/`) and truncated JSON args.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hooks import bg_collect  # noqa: E402


def _user(idx: int, text: str) -> dict:
    return {"step_index": idx, "type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}


def _plan(idx: int, cmds: list[tuple[str, dict]]) -> dict:
    return {
        "step_index": idx,
        "type": "PLANNER_RESPONSE",
        "content": None,
        "tool_calls": [{"name": name, "args": args} for name, args in cmds],
    }


def _cmd_call(cmd: str) -> tuple[str, dict]:
    return ("run_command", {"CommandLine": json.dumps(cmd)})


def _exit(idx: int, code: int, output: str) -> dict:
    return {
        "step_index": idx,
        "type": "GENERIC",
        "status": "DONE",
        "exit_code": code,
        "content": f"Created At: a\nCompleted At: b\nCommand exited with code {code}.\n\nCommand output:\n{output}",
    }


def _non_exit_generic(idx: int, status: str, content: str) -> dict:
    return {
        "step_index": idx,
        "type": "GENERIC",
        "status": status,
        "content": content,
    }


def _reply(idx: int, text: str) -> dict:
    return {"step_index": idx, "type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}


class RealWorldPitfallCoherenceTests(unittest.TestCase):
    def test_unrelated_feature_summary_is_not_paired_with_intermediate_failure(self):
        # Mirrors real turn: chained command hits `No module named 'setuptools'`, while final
        # summary explains an unrelated Sidecar UI change mentioning `sidecar.py` and `改为`.
        turn = [
            _user(0, "发个版本并修下侧边栏确认按钮"),
            _plan(
                1,
                [
                    _cmd_call(
                        "cd repo && cp lib/sidecar.py pkg/sidecar.py && "
                        "python3 -c \"import setuptools; print(setuptools.__version__)\""
                    )
                ],
            ),
            _exit(
                2,
                1,
                'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
                "ModuleNotFoundError: No module named 'setuptools'",
            ),
            _plan(3, [_cmd_call("python3 -m unittest discover -s tests")]),
            _exit(4, 0, "OK"),
            _reply(
                5,
                "全改好了：\n- Sidecar 防误删保护：pkg/sidecar.py 的「清空全部归档」改为 4 秒内二次内联确认"
                "（不依赖沙盒 Webview 里常失效的 `window.confirm`）。",
            ),
        ]
        self.assertIsNone(bg_collect._extract_pitfall_with_evidence(turn))

    def test_node_not_found_not_paired_with_unrelated_app_js_css_fix(self):
        # Mirrors real turn: `node --check app.js` fails with `command not found: node`, while
        # the final summary talks about fixing CSS in `app.js` using `改成`.
        turn = [
            _user(0, "修一下 app.js 里的乱码字符"),
            _plan(1, [_cmd_call("node --check src/app.js && python3 build.py")]),
            _exit(2, 127, "zsh:1: command not found: node"),
            _plan(3, [_cmd_call("python3 build.py")]),
            _exit(4, 0, "built"),
            _reply(
                5,
                "修复乱码字符源头：在 app.js 里把 `esc()` 改成自动把组合帽号和上划线转成纯 CSS 组件。",
            ),
        ]
        self.assertIsNone(bg_collect._extract_pitfall_with_evidence(turn))

    def test_ephemeral_inline_script_syntax_and_name_errors_are_ignored(self):
        for cmd, err in (
            ("python3 -c 'print(\\\"hello\\\")'", "SyntaxError: unexpected character after line continuation character"),
            ("python3 - <<'EOF'\nre.sub('a', 'b', 'a')\nEOF", "NameError: name 're' is not defined"),
            ("node -e 'const x = {'", "SyntaxError: Unexpected end of input"),
        ):
            turn = [
                _user(0, "检查一下文本"),
                _plan(1, [_cmd_call(cmd)]),
                _exit(2, 1, f'File "<string>", line 1\n{err}'),
                _plan(3, [_cmd_call("python3 -c 'print(1)'")]),
                _exit(4, 0, "1"),
                _reply(5, f"刚才报错 {err} 是因为引号转义写错了，已改成标准写法。"),
            ]
            self.assertIsNone(bg_collect._extract_pitfall_with_evidence(turn), cmd)

    def test_backgrounded_and_invalid_tool_steps_do_not_shift_command_binding(self):
        # Mirrors real turns where a RUNNING background task or INVALID tool call emits a
        # GENERIC step without `exit_code`. Subsequent run_command bindings must stay aligned.
        turn = [
            _user(0, "跑一下检查并起服务"),
            _plan(1, [_cmd_call("find . -maxdepth 2"), _cmd_call("npm run dev")]),
            _non_exit_generic(2, "INVALID", "Tool call invalid"),
            _exit(3, 1, "Error: listen EADDRINUSE: address already in use :::5173"),
            _plan(4, [("edit_file", {"Path": "vite.config.ts"}), _cmd_call("npm run dev -- --port 5174")]),
            _non_exit_generic(5, "DONE", "Applied 1 edit"),
            _non_exit_generic(6, "RUNNING", "Tool is running as a background task with task id: 5"),
            _plan(7, [_cmd_call("curl -s http://127.0.0.1:5174/health")]),
            _exit(8, 0, "ok"),
            _reply(9, "服务起来了。根因是 5173 端口被占用，改用 5174 端口解决。"),
        ]
        res = bg_collect._extract_pitfall_with_evidence(turn)
        self.assertIsNotNone(res)
        _key, _title, content, err, ev = res
        self.assertIn("5173", err)
        self.assertIn("cmd: npm run dev", ev)
        self.assertNotIn("find .", ev)
        self.assertIn("5173 端口被占用", content)

    def test_multi_failure_turn_selects_explained_failure_and_drops_unrelated_bullets(self):
        # Mirrors real turn 013bde08 + 581198fd: Failure #1 is an unexplained test/dep error,
        # Failure #2 is a TLS cert error, and the reply starts with unrelated architecture bullets
        # containing the word "根因" before explaining the TLS cert issue at the bottom.
        turn = [
            _user(0, "搭架构并建仓推送"),
            _plan(1, [_cmd_call("python3 -m unittest tests/test_gui.py")]),
            _exit(2, 1, "ModuleNotFoundError: No module named 'PySide6'"),
            _plan(3, [_cmd_call("gh api user --jq .login")]),
            _exit(4, 1, 'Get "https://api.github.com/user": tls: failed to verify certificate: x509: certificate is not trusted'),
            _plan(5, [_cmd_call("git init && git commit -m init")]),
            _exit(6, 0, "initialized"),
            _reply(
                7,
                "架构已搭好：\n"
                "1. Reflector（复盘官）：读取最近轨迹，找出路由误判或耗时异常的根因。\n"
                "2. Evolver（迭代官）：做最小原子改动并输出差异说明。\n\n"
                "另外建仓时触发了 TLS 报错：这通常是本机代理/抓包证书（如 Clash / Surge）未在当前 CLI 信任链里导致的。",
            ),
        ]
        res = bg_collect._extract_pitfall_with_evidence(turn)
        self.assertIsNotNone(res)
        _key, _title, content, err, ev = res
        self.assertIn("x509", err)
        self.assertIn("cmd: gh api user", ev)
        self.assertIn("代理/抓包证书", content)
        self.assertNotIn("Reflector", content)
        self.assertNotIn("PySide6", content)

    def test_file_anchor_filters_pseudo_and_stdlib_paths_and_preserves_leading_slash(self):
        self.assertEqual(
            bg_collect._extract_file_anchor("python3 -c 'import x'", 'File "<string>", line 1'),
            "",
        )
        self.assertEqual(
            bg_collect._extract_file_anchor(
                "python3 -m unittest",
                'File "/Library/Frameworks/Python.framework/Versions/3.12/lib/python3.12/unittest/loader.py", line 10',
            ),
            "",
        )
        self.assertEqual(
            bg_collect._extract_file_anchor("node --check /tmp/demo/app.js", "SyntaxError in /tmp/demo/app.js"),
            "/tmp/demo/app.js",
        )

    def test_truncated_json_tool_arg_decodes_cleanly(self):
        raw = '"cd repo && python3 - <<\'PY\'\\nimport sys\\nprint(\\"hi\\")'
        decoded = bg_collect._decode_tool_arg(raw)
        self.assertFalse(decoded.startswith('"'))
        self.assertTrue(decoded.startswith("cd repo && python3"))
        self.assertIn('\nimport sys\nprint("hi")', decoded)


if __name__ == "__main__":
    unittest.main()
