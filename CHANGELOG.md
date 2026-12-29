# Changelog

All notable changes to **Memory Vault** are documented here, along with quantitative trade-offs tracked in [benchmarks/RESULTS.md](./benchmarks/RESULTS.md).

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
