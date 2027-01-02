"""Regression tests for cross-OS Windows scope, polyglot pitfall extraction, English stopwords, and English facets."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memory_vault.facets import classify_implicit_observation, extract_explicit_remember  # noqa: E402
from memory_vault.pitfall_extractor import extract_pitfall_with_evidence  # noqa: E402
from memory_vault.search import is_contextually_relevant  # noqa: E402
from memory_vault.store import MemoryStore  # noqa: E402
from memory_vault.tokenizer import normalize_scope  # noqa: E402


def _make_turn(cmd: str, err_out: str, fix_cmd: str, reply: str, exit_code: int = 1) -> List[Dict[str, Any]]:
    return [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>Fix the build/runtime failure</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": cmd}}]},
        {"type": "GENERIC", "exit_code": exit_code, "content": err_out},
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": fix_cmd}}]},
        {"type": "GENERIC", "exit_code": 0, "content": "ok"},
        {"type": "PLANNER_RESPONSE", "content": reply},
    ]


class TestPolyglotAndEnglishHardening(unittest.TestCase):
    def test_polyglot_and_cross_os_pitfalls(self) -> None:
        cases = [
            (
                "win_cmdlet_not_found",
                _make_turn(
                    "grep foo bar.txt",
                    "grep : The term 'grep' is not recognized as the name of a cmdlet, function, script file, or operable program.",
                    "Select-String foo bar.txt",
                    "Root cause: PowerShell does not ship grep; fixed by using Select-String instead.",
                ),
                True,
            ),
            (
                "win_eperm_unlink",
                _make_turn(
                    "npm ci",
                    "Error: EPERM: operation not permitted, unlink 'C:\\dev\\project\\node_modules\\esbuild.exe'",
                    "taskkill /f /im esbuild.exe && npm ci",
                    "Root cause: esbuild.exe was locked on Windows; fixed by killing the running process before npm ci.",
                ),
                True,
            ),
            (
                "win_crlf_shebang",
                _make_turn(
                    "./scripts/deploy.sh",
                    "/usr/bin/env: 'bash\\r': No such file or directory",
                    "dos2unix scripts/deploy.sh && ./scripts/deploy.sh",
                    "Root cause: CRLF line endings broke the shebang; fixed by converting scripts/deploy.sh to LF.",
                ),
                True,
            ),
            (
                "rust_e0382_borrow_move",
                _make_turn(
                    "cargo build",
                    "error[E0382]: borrow of moved value: `cfg`\n --> src/main.rs:42:13",
                    "cargo build",
                    "Root cause: cfg was moved into spawn; fixed by cloning cfg before moving.",
                ),
                True,
            ),
            (
                "rust_e0433_unresolved",
                _make_turn(
                    "cargo test",
                    "error[E0433]: failed to resolve: use of undeclared crate or module `tokio`\n --> src/lib.rs:1:5",
                    "cargo test",
                    "Root cause: tokio was missing from dev-dependencies; fixed by adding tokio to Cargo.toml.",
                ),
                True,
            ),
            (
                "go_data_race",
                _make_turn(
                    "go test -race ./...",
                    "WARNING: DATA RACE\nWrite at 0x00c00012 by goroutine 7:\n  internal/srv/handler.go:88",
                    "go test -race ./...",
                    "Root cause: concurrent map write in handler.go; fixed by guarding the cache with sync.RWMutex.",
                ),
                True,
            ),
            (
                "go_import_cycle",
                _make_turn(
                    "go build ./...",
                    "package app/a\n\timports app/b\n\timports app/a: import cycle not allowed",
                    "go build ./...",
                    "Root cause: circular package import between app/a and app/b; fixed by moving shared types to app/types.",
                ),
                True,
            ),
            (
                "java_class_version",
                _make_turn(
                    "mvn test",
                    "java.lang.UnsupportedClassVersionError: App has been compiled by a more recent version of the Java Runtime (class file version 65.0)",
                    "JAVA_HOME=/jdk21 mvn test",
                    "Root cause: shell defaulted to Java 17 while bytecode required Java 21; fixed by setting JAVA_HOME to JDK 21.",
                ),
                True,
            ),
            (
                "java_npe_gradle",
                _make_turn(
                    "./gradlew test",
                    "FAILURE: Build failed with an exception.\njava.lang.NullPointerException: Cannot invoke String.trim() because cfg is null",
                    "./gradlew test",
                    "Root cause: cfg was null when SPRING_PROFILES_ACTIVE was unset; fixed by defaulting cfg to empty string.",
                ),
                True,
            ),
            (
                "ts_ts2307_module",
                _make_turn(
                    "npx tsc --noEmit",
                    "src/app.ts(12,24): error TS2307: Cannot find module '@/utils/auth' or its corresponding type declarations.",
                    "npx tsc --noEmit",
                    "Root cause: tsconfig paths alias @/* was missing; fixed by adding baseUrl and paths in tsconfig.json.",
                ),
                True,
            ),
            (
                "node_enospc_watchers",
                _make_turn(
                    "npm run dev",
                    "Error: ENOSPC: System limit for number of file watchers reached, watch '/app/src/index.ts'",
                    "sudo sysctl -w fs.inotify.max_user_watches=524288 && npm run dev",
                    "Root cause: inotify watcher limit hit ENOSPC; fixed by raising fs.inotify.max_user_watches to 524288.",
                ),
                True,
            ),
            (
                "docker_exec_format_error",
                _make_turn(
                    "docker run myapp:latest",
                    "exec /app/server: exec format error",
                    "docker buildx build --platform linux/amd64 -t myapp:latest . && docker run myapp:latest",
                    "Root cause: arm64 image ran on amd64 host causing exec format error; fixed by building with --platform linux/amd64.",
                ),
                True,
            ),
            (
                "pg_role_not_exist",
                _make_turn(
                    "psql -U app -d mydb",
                    'psql: error: connection to server on socket failed: FATAL: role "app" does not exist',
                    "createuser app && psql -U app -d mydb",
                    'Root cause: Postgres role "app" was never created; fixed by running createuser app.',
                ),
                True,
            ),
            (
                "english_generic_negative_chatter",
                _make_turn(
                    "pytest -q",
                    "AssertionError: expected 200 got 500",
                    "pytest -q",
                    "Fixed! All tests pass now and the dashboard looks great.",
                ),
                False,
            ),
        ]
        for name, turn, expect_hit in cases:
            with self.subTest(case=name):
                res = extract_pitfall_with_evidence(turn)
                self.assertEqual(res is not None, expect_hit, f"{name}: got {res}")

    def test_windows_paths_do_not_prepend_posix_cwd(self) -> None:
        if os.name == "nt":
            return
        self.assertEqual(normalize_scope(r"c:\dev\project\\"), r"C:\dev\project")
        self.assertEqual(normalize_scope(r"D:/work/my-repo/sub"), r"D:\work\my-repo\sub")
        self.assertEqual(normalize_scope(r"\\srv\share\proj\\"), r"\\srv\share\proj")
        self.assertEqual(normalize_scope(r"C:\\"), r"C:\\"[:3])

    def test_english_filler_words_do_not_trigger_pre_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(db_path=Path(td) / "mem.db", auto_mirror=False)
            store.save(
                category="context",
                key="ctx.en.filler",
                title="Long day diary note",
                content="I have been working many hours for a long time every day with my vintage camera.",
                importance=3,
            )
            hits = store.search(
                "How long have I been having many tips for a new day lately?",
                drop_stopwords=True,
                record_hits=False,
            )
            self.assertFalse(any(is_contextually_relevant(h) for h in hits))

    def test_english_facets_explicit_implicit_temp_and_questions(self) -> None:
        self.assertIsNotNone(extract_explicit_remember("Please always use pnpm instead of npm in this repo"))
        self.assertIsNotNone(extract_explicit_remember("Remember to always run pytest with -q"))
        neg = extract_explicit_remember("Never force push to main branch")
        self.assertIsNotNone(neg)
        self.assertIn("never", neg[2].lower())

        self.assertEqual(classify_implicit_observation("Keep answers concise please")[0], "pref.style.concise")
        self.assertIsNotNone(classify_implicit_observation("Don't use emojis in responses"))
        self.assertIsNotNone(classify_implicit_observation("I prefer TypeScript strict mode over plain JS"))

        self.assertIsNone(classify_implicit_observation("For now just skip linting so we can ship"))
        self.assertIsNone(classify_implicit_observation("Keep it short just for this time"))
        self.assertIsNone(classify_implicit_observation("Why does pnpm fail on Windows?"))
        self.assertIsNone(extract_explicit_remember("Always use pnpm?"))

    def test_semantic_retriever_model_isolation(self) -> None:
        from memory_vault.semantic import SqliteVecRetriever

        class _FakeProvider:
            def __init__(self, label: str, vec_map: Dict[str, List[float]]) -> None:
                self.model_name = label
                self.dimension = 4
                self._vec_map = vec_map

            def embed(self, texts: Any) -> List[List[float]]:
                return [self._vec_map.get(str(t), [1.0, 0.0, 0.0, 0.0]) for t in texts]

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sem_iso.db"
            prov_a = _FakeProvider("model-a", {"q": [1.0, 0.0, 0.0, 0.0]})
            prov_b = _FakeProvider("model-b", {"q": [1.0, 0.0, 0.0, 0.0]})
            ret_a = SqliteVecRetriever(prov_a, model_label="model-a", min_score=0.2)
            ret_b = SqliteVecRetriever(prov_b, model_label="model-b", min_score=0.2)

            store_a = MemoryStore(db_path=db, auto_mirror=False, retriever=ret_a)
            store_a.save(
                category="context",
                key="ctx.model.a",
                title="Stored under model A",
                content="Should never leak to model B vector queries.",
                importance=3,
            )
            with store_a._connect() as conn:
                hits_a = ret_a.retrieve(conn, "q", limit=5)
                hits_b = ret_b.retrieve(conn, "q", limit=5)

            self.assertEqual([h["key"] for h in hits_a], ["ctx.model.a"])
            self.assertEqual(hits_b, [])


if __name__ == "__main__":
    unittest.main()
