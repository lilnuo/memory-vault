"""Suite 6 (v1.3.1 -> v1.4.0): auto-captured pitfall quality, evidence anchors, scope isolation, and tombstone replay.

The corpus mirrors real auto-captured entries observed in a live vault (chatter replies stored
as "fixes", `diff`/`grep`/`rg` exit-1 treated as failures, secret-bearing commands, duplicates
of curated pitfalls), plus genuine failure -> recovery -> explained-fix turns that SHOULD be captured.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from hooks import bg_collect
from lib import store as store_mod
from lib.store import MemoryStore

# ---------------------------------------------------------------------------
# v1.3.0 extractor, copied verbatim (minus comments) as the control group.
# ---------------------------------------------------------------------------
_LEGACY_TRIVIAL_CMD_RE = re.compile(r"^\s*(?:ls|pwd|cat|head|tail|grep|rg|find|which|echo|true|false)\b")


def _legacy_error_snippet(content: str) -> str:
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip()]
    filtered = [ln for ln in lines if not ln.startswith(("Created At:", "Completed At:", "Command:", "CommandLine:"))]
    for ln in filtered:
        if re.search(r"(?:error|err|fail|exception|traceback|denied|not found|conflict|fatal|cannot|报错|失败|错误)", ln, re.IGNORECASE):
            return ln[:180]
    return filtered[-1][:180] if filtered else ""


def _legacy_extract(turn: List[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
    failed, recovered, final_reply = [], False, ""
    for step in turn:
        if step.get("type") == "GENERIC" and "exit_code" in step:
            code = step.get("exit_code")
            m = re.search(r"(?:CommandLine|Command):\s*(.+)", str(step.get("content") or ""))
            cmd = m.group(1).strip()[:120] if m else ""
            if isinstance(code, int) and code != 0:
                if cmd and _LEGACY_TRIVIAL_CMD_RE.match(cmd):
                    continue
                failed.append(step)
            elif code == 0 and failed:
                recovered = True
        elif step.get("type") == "PLANNER_RESPONSE" and step.get("content"):
            final_reply = str(step["content"])
    if not failed or not recovered or not final_reply or not bg_collect.PITFALL_SIGNAL_RE.search(final_reply):
        return None
    snippet = _legacy_error_snippet(str(failed[0].get("content") or ""))
    if not snippet:
        return None
    lines = [ln.strip() for ln in final_reply.splitlines() if ln.strip() and not ln.strip().startswith(("```", "---", "#"))]
    fix = " ".join(lines[:2])[:220]
    if not fix:
        return None
    return f"auto.pitfall.{hashlib.sha1(snippet.lower().encode()).hexdigest()[:10]}", f"现象: {snippet} | 处理记录: {fix}"


# ---------------------------------------------------------------------------
# Labeled corpus (16 desensitized turns)
# ---------------------------------------------------------------------------
def _turn(cmd: str, code: int, output: str, reply: str) -> List[Dict[str, Any]]:
    return [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n跑一下\n</USER_REQUEST>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "content": None,
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}]},
        {"step_index": 2, "type": "GENERIC", "exit_code": code,
         "content": f"Created At: a\nCompleted At: b\nCommand exited with code {code}.\n\nCommand output:\n{output}"},
        {"step_index": 3, "type": "PLANNER_RESPONSE", "content": None,
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("true && echo ok")}}]},
        {"step_index": 4, "type": "GENERIC", "exit_code": 0, "content": "Command exited with code 0.\n\nok"},
        {"step_index": 5, "type": "PLANNER_RESPONSE", "content": reply, "tool_calls": []},
    ]


GOOD = [
    _turn("npm run dev", 1, "Error: listen EADDRINUSE: address already in use :::5173",
          "起来了。\n\n根因是 5173 端口被上次没退出的 vite 进程占着，改用 --port 5174 解决。"),
    _turn("python3 scripts/app.py", 1,
          'Traceback (most recent call last):\n  File "scripts/app.py", line 4, in <module>\nModuleNotFoundError: No module named \'yaml\'',
          "跑通了。\n\n原因是系统 Python 没装 PyYAML，pip 又吃不到证书；改用内置 YAML 子集解析器绕过了依赖。"),
    _turn("./deploy.sh", 126, "zsh: permission denied: ./deploy.sh",
          "好了。\n\n由于脚本没有可执行位导致 permission denied，chmod +x 之后解决。"),
    _turn("docker compose up", 1, "Error response from daemon: Ports are not available: 5432 already in use",
          "搞定。\n\n根因是本机 Postgres 占用了 5432，把 compose 映射改成 5433 解决。"),
    _turn("pytest tests/test_api.py", 2, "ImportError: No module named 'my_pkg.core'",
          "通了。\n\n原因在于 src 布局未以 editable 安装且缺 pythonpath，改用 pyproject.toml 配置 pythonpath=src 解决。"),
    _turn("python3 scripts/migrate.py", 1, "sqlite3.OperationalError: database is locked",
          "稳了。\n\n根因是并发写连接未开启 WAL 与 busy_timeout，改为启用 PRAGMA journal_mode=WAL 和 busy_timeout=5000 规避。"),
]

JUNK = [
    # Real junk #6: SyntaxError + release-chatter reply
    _turn("python3 -c 'x ='", 1, "SyntaxError: invalid syntax",
          "全撸完了。**memory-vault v1.2.0** 已经全部合入并通过了双环境测试，版本也更新了。\n\n1. 纯 Python 零依赖面板"),
    # Real junk #7: node missing + unrelated review chatter
    _turn("node build.js", 127, "zsh:4: command not found: node",
          "把你上轮迭代查出来的 5 个坑逐个按头核了一遍——先提醒你一个仓库状态坑，版本不一致。"),
    # Real junk #4: test failure + victory-lap reply
    _turn("python3 -m unittest", 1, "test_yaml_loader (t.T) ... ERROR",
          "干完了，这波实测直接抓出一个真 Bug，顺手跑通了第一次迭代，已修复并推送。"),
    # diff exit 1 = "files differ"
    _turn("cd repo && diff -rq . ~/installed", 1, "Only in .: CHANGELOG.md\nFiles a and b differ",
          "安装目录和仓库版本不一致，修复前先把差异列出来。"),
    # grep exit 1 = "no match"
    _turn("cd src && grep -rn TODO .", 1, "",
          "没有遗留 TODO，修复工作已全部完成。"),
    # rg exit 1 = "no match"
    _turn("rg 'DEPRECATED' lib/", 1, "",
          "全部清理干净了，没有任何残留。"),
    # Non-zero exit without any error line
    _turn("make bundle", 2, "building 42 objects...\nwriting dist/",
          "重新打包一次就好了，已修复。"),
    # Secret-bearing command line must never be captured
    _turn("curl -H 'Authorization: Bearer sk-live-secret-token-1234567890abcdef' https://api.example.com", 22,
          "curl: (22) The requested URL returned error: 401",
          "根因是旧的 API token 已过期，改用环境变量里的新 token 解决。"),
    # Real dogfooding junk #9: chained command hits setuptools missing, final summary explains unrelated UI change
    _turn("cd repo && cp lib/sidecar.py pkg/sidecar.py && python3 -c 'import setuptools'", 1,
          'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nModuleNotFoundError: No module named \'setuptools\'',
          "Sidecar 防误删保护：pkg/sidecar.py 的清空按钮改为 4 秒内二次内联确认。"),
    # Real dogfooding junk #10: `node` missing in check step, final summary explains unrelated CSS fix in app.js
    _turn("node --check src/app.js && python3 build.py", 127,
          "zsh:1: command not found: node",
          "修复乱码字符源头：在 app.js 里把 esc() 改成纯 CSS 组件渲染。"),
    # Real dogfooding junk #11: ephemeral inline python -c syntax typo
    _turn("python3 -c 'print(\\\"hi\\\")'", 1,
          'File "<string>", line 1\nSyntaxError: unexpected character after line continuation character',
          "之前进度条未重置导致第 2 阶段直接飙到 100%，已改用阶段独立计数。"),
    # Real dogfooding junk #12: normal TDD unittest AssertionError with unrelated release summary
    _turn("PYTHONPATH=src python3 -m unittest discover -s tests", 1,
          "AssertionError: 'branch_learn' != 'branch_build_fix'",
          "新增自包含夹具与只读基准 build_fix_v1.json，用于防止回归导致单测失败。"),
]

DUPLICATE = [
    _turn("git push origin main", 128, "fatal: failed to get: -25320",
          "推上去了。\n\n根因是 HTTPS remote 走 macOS 钥匙串，非交互终端拿不到凭据，改用 SSH + id_ed25519 解决。"),
    _turn("docker compose up -d", 1, "bind: address already in use on port 5432",
          "好了。\n\n根因是本机 Homebrew Postgres 占用 5432 端口，把 Docker Compose 容器端口改成 5433 避开冲突。"),
]


def run_pitfall_suite(tmp_p: Path) -> Dict[str, Any]:
    tmp_p = tmp_p.resolve()
    # --- capture precision ---
    legacy_good = sum(1 for t in GOOD if _legacy_extract(t))
    legacy_junk = sum(1 for t in JUNK if _legacy_extract(t))
    legacy_dup = sum(1 for t in DUPLICATE if _legacy_extract(t))  # v1.3.0 had no curated-dedup

    good_extracted = [bg_collect._extract_pitfall_with_evidence(t) for t in GOOD]
    new_good = sum(1 for r in good_extracted if r is not None)
    new_good_with_ev = sum(1 for r in good_extracted if r is not None and bool(r[4]))
    new_junk = sum(1 for t in JUNK if bg_collect._extract_pitfall_with_evidence(t))

    db = tmp_p / "pitfall_suite.db"
    store = MemoryStore(db_path=db, auto_mirror=False)
    store.save(
        category="pitfall", key="pitfall.github_push_ssh", importance=4,
        title="GitHub 非交互推送需走 SSH + id_ed25519",
        content="现象：HTTPS remote 报 macOS 钥匙串错误 `fatal: failed to get: -25320` | 根因：钥匙串无凭据 | 避坑：SSH + id_ed25519",
    )
    store.save(
        category="pitfall", key="pitfall.docker_pg_port", importance=4,
        title="Docker Compose 5432 端口冲突",
        content="现象: bind 5432 failed | 根因: 本机 Homebrew Postgres 占用 5432 端口 | 避坑: Docker Compose 容器映射到 5433",
    )
    new_dup = 0
    for t in DUPLICATE:
        res = bg_collect._extract_pitfall_with_evidence(t)
        if res and not bg_collect._covered_by_existing(store, res[0], res[3], "global", title=res[1], content=res[2]):
            new_dup += 1

    def _precision(good: int, junk: int, dup: int) -> float:
        total = good + junk + dup
        return round(good / total * 100, 1) if total else 100.0

    # --- startup pollution: auto entries reaching the SessionStart index ---
    home = tmp_p / "fake_home"
    project = home / "Desktop" / "game"
    project.mkdir(parents=True, exist_ok=True)
    (home / ".git").mkdir(exist_ok=True)
    with mock.patch.object(store_mod, "_home_dir", return_value=home):
        s2 = MemoryStore(db_path=tmp_p / "pollution.db", auto_mirror=False)
        s2.save(category="pitfall", title="curated global four", content="x", importance=4)
        for res in good_extracted:
            if not res:
                continue
            key, title, content, _snip, evidence = res
            s2.save(
                category="pitfall", key=key, title=title, content=content, evidence=evidence,
                scope=str(project), tags=["auto-captured"], importance=bg_collect.AUTO_PITFALL_IMPORTANCE,
            )
        _, indexed = s2.get_startup_bundle(scopes=[str(project)])
        new_auto_in_index = sum(1 for m in indexed if "auto-captured" in m["tags"])
        # v1.3.0 rule: every non-global ★3 entry was indexed, and sorted ahead of global ★4.
        legacy_auto_in_index = legacy_good + legacy_junk + legacy_dup
        new_scope = store_mod.normalize_scope(str(project))

    # --- tombstone replay (measured, not asserted) ---
    s3 = MemoryStore(db_path=tmp_p / "tomb.db", auto_mirror=False)
    mem, _ = s3.save(category="preference", title="以后一律用 tabs 缩进", content="缩进统一使用 tabs")
    s3.delete(memory_id=mem["id"], forget=True)
    _, replay_action = s3.save(
        category="preference", title="以后一律用 tabs 缩进", content="缩进统一使用 tabs",
        respect_tombstones=True,
    )

    def _mask_tmp(val: str) -> str:
        return str(val).replace(str(tmp_p), "<TMP>")

    return {
        "corpus": {"good": len(GOOD), "junk": len(JUNK), "duplicate_of_curated": len(DUPLICATE), "total": len(GOOD) + len(JUNK) + len(DUPLICATE)},
        "v1.3.0": {
            "good_captured": legacy_good,
            "junk_captured": legacy_junk,
            "duplicates_captured": legacy_dup,
            "precision_pct": _precision(legacy_good, legacy_junk, legacy_dup),
            "auto_entries_in_startup_index": legacy_auto_in_index,
            "stray_home_git_scope": _mask_tmp(str(home)),
        },
        "v1.4.0": {
            "good_captured": new_good,
            "good_with_evidence": new_good_with_ev,
            "junk_captured": new_junk,
            "duplicates_captured": new_dup,
            "precision_pct": _precision(new_good, new_junk, new_dup),
            "auto_entries_in_startup_index": new_auto_in_index,
            "stray_home_git_scope": _mask_tmp(new_scope),
        },
        "fake_home": _mask_tmp(str(home)),
        "tombstone_replay_blocked": replay_action == "skipped",
    }
