# Changelog

All notable changes to **Memory Vault** are documented here, along with quantitative trade-offs tracked in [benchmarks/RESULTS.md](./benchmarks/RESULTS.md).

## [v1.3.1] — Scope Isolation, Auto-Pitfall Quality & Sidecar Hardening
- **Scope isolation**: `resolve_git_root` never treats `$HOME` as a project root and never climbs above it. A stray `~/.git` (dotfiles repo / accidental `git init`) previously collapsed every project under `$HOME` into one shared scope. Existing `$HOME`-scoped rows are migrated to `global` on startup.
- **Auto-captured pitfall quality (`hooks/bg_collect.py`)**:
  - The symptom must be a genuine error line (no fallback to the last output line); `diff`/`grep`/`rg`/`cmp`/`test` exit code 1 is no longer treated as a failure. Commands are now taken from the transcript's tool calls (the old `Command:` regex never matched real transcripts).
  - The "fix" is distilled from reply sentences that state a cause or a concrete change (`根因/是因为/改用/绕过/...`), instead of blindly storing the reply's first two lines (usually chatter). Bare claims like "已修复" no longer qualify.
  - Skips capture when the key already exists (never overwrites a promoted/edited entry) or a curated pitfall already documents the same symptom.
  - Auto pitfalls are stored at `★2`: still recalled by `PreInvocation`/`memory_search` on relevance, but never injected at `SessionStart`.
- **Collector robustness**: reads whole lines only (a trailing line still being written is no longer skipped-and-lost; lines >256 KiB are no longer split), defers an incomplete trailing turn to the next run, and serializes concurrent Stop hooks with an `flock` so `collector_state.json` cannot lose updates.
- **Startup bundle ranking**: project scope is now a score bonus instead of an absolute tier, so a project `★3` can no longer outrank a global `★4`; candidate pool widened 60 → 200 so global `★5` redlines can't be crowded out by large projects; auto-captured entries never enter the startup index.
- **SQLite connections are now actually closed** (`sqlite3.Connection.__exit__` only commits) and rolled back on error.
- **MCP `memory_export_markdown`**: a scope-filtered export without `output_path` no longer overwrites the full `MEMORIES.md` mirror with a subset.
- **Sidecar hardening**: rejects non-loopback `Host` headers (DNS-rebinding could read `/`, which embeds the UI token) and requires `Content-Type: application/json` on mutations (blocks cross-site "simple request" CSRF when no token is configured).
- **Tests & benchmark**: added `tests/test_v131.py` (20 stdlib-unittest regression tests, Python 3.9 + 3.12) and benchmark Suite 6 (auto-pitfall precision 36.4% → 100% on a labeled corpus; startup-index pollution 11 → 0). Tombstone metric is now measured instead of hard-coded.

## [v1.3.0] — Cross-Session Observation Pool & Context-Aware Recall Gating
- **Two-Stage Preference Learning (`observations` table + `lib/facets.py`)**:
  - Added SQLite `observations` staging pool (`0` prompt token cost while observing) so implicit preferences are no longer promoted from a single turn.
  - Added canonical developer preference facets (`pref.style.concise`, `pref.code.zero_deps`, `pref.tool.pnpm`, etc.) plus temporary-qualifier filtering (`这次/先/暂时/临时/for now`), enabling paraphrases across `>= 2` distinct conversations to converge cleanly and auto-promote with zero duplicates.
  - Added `memory_observe` and `memory_observations` MCP tools so the active conversation model can perform zero-extra-cost semantic normalization.
  - Added **「观察中」** view in the Sidecar UI to inspect pending observations (`1/2 对话`), manually promote early, or dismiss into SHA-256 tombstones.
- **Context-Aware `PreInvocation` Precision Gating**:
  - Split filtering into hard `STOPWORDS` + soft `GENERIC_CONTEXT_TERMS` (`代码/文件/项目/配置/报错/token/...`).
  - Required concrete domain alignment (`>= 2` specific terms, or specific Latin/title-tag hit), lowered per-turn cap to `3 items / 900 chars`, and stopped counting filtered-out candidates as `hit_count`.
- **Controlled Benchmark & Versioned Repo**:
  - Added reproducible benchmark suite (`benchmarks/eval_versions.py`) comparing v1.0 → v1.3 on startup token efficiency, FPR/TPR, one-off noise leakage, cross-session paraphrase promotion, and hook latency.

## [v1.2.0] — Tombstones, Compaction Sync, Byte-Offset Collector & Python Sidecar UI
- **Inspired by auditing `Echo-Smith/Agy-zmemory` & `Echo-Smith/agy-powertools-mods-hy-memory`**:
  - Added SQLite `tombstones` table (SHA-256 normalized content hashing) + `memory_delete(..., forget=true)` so forgotten memories are never resurrected by background capture.
  - Added storage-layer secret/credential guard (`sk-`, `ghp_`, `AKIA`, `AIza`, private keys, `api_key=`).
  - Added `Compaction Sync` in `PreInvocation`: detects `initialNumSteps` regression after `/compact` and automatically re-injects startup memories.
  - Upgraded `bg_collect.py` to chunked `byte_offset` reading (256 KiB cap) and explicit `"忘掉..."` handling.
  - Added prompt-injection tag neutralization (`<SYSTEM_MESSAGE>`, `<memory>`, etc.) and explicit background-reference framing.
  - Built zero-dependency pure-Python Antigravity Sidecar Web UI (`sidecars/memory-vault/`) with timing-safe token auth, `/preload.js` theme integration, and zero `innerHTML`/`eval`.

## [v1.1.0] — Progressive Disclosure, Git-Root Scoping, Decay & Async `Stop` Collector
- **Inspired by `claude-mem`, `mcp-memory-service`, and `basic-memory`**:
  - Implemented 2-tier progressive disclosure (`SessionStart` injects `★5` full + `★4` compact 1-line index; added `memory_get` tool; `PreInvocation` expands indexed `★4` entries on demand).
  - Normalized project scopes to Git repository root (including `git worktree` → main repo root).
  - Added 90-day recency decay (`★5` exempt) and `hit_count` bonus to FTS5 search ranking.
  - Added atomic auto-mirrored `~/.gemini/memory-vault/MEMORIES.md` on every write/delete.
  - Added detached zero-latency `Stop` hook + `bg_collect.py` fallback collector for silent background capture.

## [v1.0.0] — Initial Zero-Dependency SQLite FTS5 Memory Plugin
- Local SQLite (WAL mode) + FTS5 with custom CJK unigram/bigram + English/code tokenization.
- Zero-dependency Python stdio MCP server (`memory_save`, `memory_search`, `memory_list`, `memory_delete`, `memory_export_markdown`, `memory_stats`).
- `SessionStart` & debounced `PreInvocation` (`invocationNum == 0`) lifecycle hooks + `rules/AGENTS.md` + `skills/memory-management/SKILL.md`.
