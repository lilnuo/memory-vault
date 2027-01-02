# Changelog

All notable changes to **Memory Vault** are documented here, along with quantitative trade-offs tracked in [benchmarks/RESULTS.md](./benchmarks/RESULTS.md).

## [v1.6.0] — Cross-Client Ecosystem, Bidirectional Markdown Sync, Opt-in Reflect/Consolidate & Hotspot Slim-Down
- **MCP `resources` Support & Dispatch Decomposition (`memory_vault/mcp_server.py`)**:
  - Advertised `capabilities.resources` in `initialize` and implemented `resources/list` (`memory://index`, `memory://mirror`, `memory://stats`), `resources/templates/list` (`memory://item/{id}`, `memory://scope/{name}`), and `resources/read` (returning JSON-RPC `-32002` on missing items or unknown URIs).
  - Refactored `_handle_tool_call` into focused per-tool functions routed via `_TOOL_HANDLERS`.
- **First-Class Claude Code Adapter (`adapters/claude-code/`, `cli.py`)**:
  - Added drop-in lifecycle hooks (`session_start.py`, `user_prompt_submit.py`, `stop_collector.py`, `bg_collect_claude.py`, `settings.snippet.json`, `README.md`) reusing shared `is_contextually_relevant`, `pitfall_extractor`, and optional `reflect`.
  - Extended `memory-vault-cli client-config --client claude-code --with-hooks` to emit both MCP and hooks configuration snippets.
- **Bidirectional `MEMORIES.md` Hash Protection & `sync-md` (`memory_vault/mirror.py`, `store.py`, `cli.py`)**:
  - Serialized mirror hash checks and atomic writes under `mirror.lock` with `vault_meta["last_mirror_sha256"]` so manual edits to `MEMORIES.md` are preserved (`mirror_dirty="1"` + preview written to `MEMORIES.vault.md`) instead of silently overwritten.
  - Added `parse_markdown_entries()`, `sync_from_markdown()` (enforcing secret and `protected` guards unless `--force`), `memory-vault-cli sync-md [--file PATH] [--dry-run] [--force]`, `export --force`, and `mirror_dirty` in `doctor`.
- **Optional Opt-In Async `reflect` Extractor & Sleep-Time `consolidate` (`memory_vault/reflect.py`, `archive.py`, `cli.py`)**:
  - Added zero-dependency stdlib `reflect.py` (disabled by default; activated only when `MEMORY_VAULT_REFLECT_PROVIDER=ollama|openai_compat` is set) with secret redaction, tombstone checks, confidence gating (`>= 0.75`), evidence enforcement (`evidence_policy="reject"`), and observation-pool routing for preferences.
  - Added `consolidate_in_conn()` and `memory-vault-cli consolidate [--dry-run] [--threshold 0.72]` to merge near-duplicate same-scope/same-category memories losslessly via `superseded_by`/`valid_until` links (never degrading `protected` or `★5` rows) and sweep stale cold entries.
- **Hotspot Slim-Down (`memory_vault/migrations.py`, `memory_vault/pitfall_extractor.py`, `memory_vault/search.py`)**:
  - Extracted schema DDL, `v1..v6` migrations, and `_is_schema_ready_readonly()` from `db.py` into `migrations.py` with full backwards-compatible re-exports.
  - Extracted pure pitfall extraction and bilingual coherence gating from `adapters/antigravity/hooks/bg_collect.py` into shared `pitfall_extractor.py` (used by both Antigravity and Claude Code collectors) with full backwards-compatible aliases.
  - Moved `is_contextually_relevant()` into `memory_vault/search.py` for reuse across client hook adapters.

## [v1.5.0] — Dual-Path Hybrid Retriever, Schema v6 Fact Evolution, Hit Separation & Negation Gating
- **True Dual-Path `Retriever` Protocol & Optional Semantic Engine (`memory_vault/search.py`, `memory_vault/semantic.py`)**:
  - Added `@runtime_checkable class Retriever(Protocol)` and `reciprocal_rank_fusion()` (RRF) so dense semantic recall runs **in parallel** with FTS5 and recovers zero-lexical-overlap queries even when FTS5 returns `[]` (replacing the limitation of post-retrieval-only `Reranker`).
  - Added zero-import-cost `memory_vault/semantic.py` (`EmbeddingProvider`, stdlib `OllamaEmbeddingProvider`, lazy `FastEmbedProvider`, and `SqliteVecRetriever` with automatic `sqlite-vec`/`vec0` acceleration + pure-Python cosine fallback over L2-normalized `array('f')` BLOBs), plus optional extra `pip install "memory-vault[semantic]"`. Core `dependencies = []` remains unchanged.
- **Schema `v6`: Bi-Temporal Fact Evolution & Hit Separation (`memory_vault/db.py`, `memory_vault/archive.py`, `store.py`, `mcp_server.py`, `cli.py`)**:
  - Auto-migrated `supersedes_id`, `superseded_by`, `valid_until`, `inject_count`, and `use_count` (`PRAGMA user_version = 6`), with instant `v5 -> v6` migration (no unnecessary FTS rebuild) and read-only startup fast-path column checks.
  - Added `supersedes_id` / `supersedes_key` / `valid_until` on `save()` (honoring PR #1 write-protection on superseded targets), chronological `get_evolution_chain()`, default exclusion of superseded/expired entries from active recall/lists/startup/`MEMORIES.md`, MCP `memory_get(include_history=true)` + `include_superseded`, and CLI `history <id_or_key>` / `doctor` `schema_v15_ready`.
  - Separated passive `PreInvocation` injections (`inject_count`) from explicit tool reads (`use_count`) so passive-only false injections no longer permanently exempt stale low-star entries from cold auto-archiving.
- **Negation/Contrast Filtering, CJK Bigram Dedup, Cross-Stack Guard & Observation Hygiene (`tokenizer.py`, `search.py`, `pre_invocation.py`, `facets.py`)**:
  - Added bilingual `extract_negated_terms()` (stripping excluded anchors such as `Nginx 以外`, `不是 MySQL`, `without Docker`), `count_independent_terms()` (merging overlapping CJK bigrams like `找不`+`不到` and `不生`+`生效`), broader symptom `GENERIC_CONTEXT_TERMS`, and a cross-stack entity conflict guard in `pre_invocation.py`.
  - Tightened `pref.style.concise` and `IMPLICIT_PREF_RE` in `facets.py` to stop mis-capturing complaints/phrases like `"答案过于简洁了"`, `"读完以后"`, and `"要不要再测"`.

## [v1.4.1] — Pitfall Coherence, Zero-Write-Lock Startup, Multi-Repo Scope & Store Modularization
- **Auto-Pitfall Coherence & Transcript Binding (`adapters/antigravity/hooks/bg_collect.py`, `BF-05`)**:
  - Replaced FIFO `pending_cmds` tracking with per-`PLANNER_RESPONSE` batch 1:1 pairing so `RUNNING` background tasks and `INVALID` tool steps no longer shift subsequent `run_command` bindings; improved truncated JSON tool-arg decoding.
  - Filtered ephemeral inline script typos (`python -c`, heredocs, `node -e` `SyntaxError`/`NameError`), pseudo `<string>` / stdlib file anchors, and preserved leading `/` on absolute paths.
  - Added symptom-anchor + bilingual error-domain bridge gating (`_score_and_distill_fix_note`) with multi-failure best-match selection so unrelated summary bullets are never paired with intermediate command errors.
  - Fixed `ERROR_LINE_RE` (`address already in use`) and body-only similarity dedup for synthetic auto-captured titles in `_covered_by_existing()`.
  - Added 7 regression tests (`tests/test_v141_pitfall_coherence.py`), fixed invalid fixture pairings in `tests/test_v131.py` and `BF-02`, expanded `benchmarks/pitfall_suite.py` (`N = 16 -> 20`), and archived `BF-05`.
- **Zero-Write-Lock Startup Fast Path & Lock-Upgrade-Safe Hits (`memory_vault/db.py`, `memory_vault/store.py`)**:
  - Added `_is_schema_ready_readonly()` fast path in `init_schema()` so steady-state read-only hooks (`SessionStart` / `PreInvocation`) verify `user_version`, FTS5 columns, non-empty FTS, and `$HOME` hygiene without executing `PRAGMA journal_mode=WAL`, `BEGIN IMMEDIATE`, or table-wide `UPDATE`s.
  - Separated `hit_count` updates in `MemoryStore.search()` and `MemoryStore.get_many()` into dedicated `BEGIN IMMEDIATE` transactions (`_record_hits`), eliminating read→write lock-upgrade races; added optional `include_archived=True` filter to `get_many()`.
- **Multi-Repo Parent Workspace Scope Inference & Discovery (`memory_vault/search.py`, `hooks/`)**:
  - Added `include_child_scopes` support (with SQL `LIKE` escaping and strict non-Git / non-`$HOME` parent guards) to `build_scope_filter_clause`, `search`, `list_memories`, and `get_startup_bundle`; enabled in `session_start.py` and `pre_invocation.py` while keeping sibling Git repos isolated.
  - Added `_infer_turn_scope()` in `bg_collect.py` to attribute auto-captured pitfalls inside a non-Git parent workspace directly to the touched child Git repository (`file:` anchor → failing `cd` → unambiguous turn tool paths).
- **Store Modularization (`memory_vault/observations.py`, `archive.py`, `mirror.py`, `store.py`)**:
  - Extracted tombstone/observation state machine into `memory_vault/observations.py`, cold-archiving/stats/runtime-report logic into `memory_vault/archive.py`, and atomic Markdown mirror/export helpers into `memory_vault/mirror.py`, slimming `memory_vault/store.py` down from 1,394 lines to a focused facade.
  - Preserved schema `v5` write-protection (`protected`), bidirectional provenance (`source_doc` / `revision` / `query_by_source`), and idempotency deduplication (`idempotency_key`) merged via PR #1, including v5 column checks in `_is_schema_ready_readonly()`.
  - Added conversational transitional bigrams to `STOPWORDS` and `"方案"` to `GENERIC_CONTEXT_TERMS` to eliminate false-positive `PreInvocation` matches inside parent workspaces.
  - Added `tests/test_v141_option_a.py` and replaced hardcoded version check in `tests/test_v140_production.py` with `memory_vault.__version__`.

## [v1.4.0] — Governance Loop, Cross-Client Packaging & Real-Scale Benchmarks (`N = 88`)
- **Evidence Verification (`memory_vault/facets.py`, `memory_vault/store.py`, `hooks/bg_collect.py`)**:
  - Added smooth auto-migrated `evidence` column on `memories` (indexed in FTS5, guarded against secrets, rendered in `MEMORIES.md`, editable in Sidecar UI).
  - Added `assess_evidence()` for `pitfall` and `decision` writes with `evidence_policy="warn" | "stage" | "reject"`, allowing ungrounded candidates to warn, downgrade to the `observations` pool, or be rejected before polluting long-term memory.
  - Enhanced `bg_collect.py` with `_extract_pitfall_with_evidence()` to record structured `cmd:` / `file:` / `err:` anchors on auto-captured pitfalls while keeping backwards compatibility.
- **Free-Text Similarity Dedup & Paraphrase Convergence**:
  - Added zero-dependency hybrid weighted Dice/containment similarity scoring (`compute_text_similarity`) over normalized code/Latin identifiers and CJK bigrams, backed by FTS5 candidate recall (`find_similar`).
  - `MemoryStore.save()` and MCP `memory_save` now support `on_similar="warn" | "merge" | "conflict" | "ignore"` (merging preserves higher importance, merges tags/evidence, and protects `★5` redlines and curated entries from degradation).
  - `MemoryStore.observe()` now converges non-canonical free-text paraphrases (`obs.*`) across distinct conversations so habits outside the hardcoded canonical facets also auto-promote cleanly with zero duplicates.
- **Cold Auto-Archiving (`★5` Exempt) & Sidecar Management**:
  - Added smooth auto-migrated `archived_at` column and `vault_meta` table; archived memories are excluded from active `list`, `search`, `SessionStart`, `PreInvocation`, and `MEMORIES.md`.
  - Added `archive()`, `unarchive()`, `auto_archive_stale()` (auto-captured `30d`, low-star `60d`, untouched `★3` `90d`, with hard `★5`/`★4`/reused exemptions), and `purge_archived()`.
  - Added throttled daily background sweep in `bg_collect.py`, new MCP tool `memory_archive`, and a dedicated **「归档」** view in the Sidecar UI (scan, restore, purge with 2-step confirmation, and `evidence` editor).
- **Bug Fixes & Resilience**:
  - Fixed `META_IGNORE_RE` in `bg_collect.py` where bare `"插件"` silently dropped explicit `"记住：核心插件代码必须兼容 Python 3.9"` directives (`BF-01`).
  - Added automatic `memories_fts` index rebuild on startup if `memories` has rows while the FTS index is empty.
- **Real-Scale Benchmarks (`N = 88`) & Anonymized Runtime Stats**:
  - Expanded `benchmarks/eval_versions.py` & `benchmarks/pitfall_suite.py` to `N = 88` desensitized samples plus 4 real reproducible boundary failure-case regressions (`BF-01`..`BF-04`).
  - Added strictly anonymized `MemoryStore.runtime_report()`, MCP `memory_stats(anonymized_report=true)`, and `benchmarks/export_runtime_stats.py`.
- **Cross-Client Packaging, Architecture Refactor & CI**:
  - Decomposed `store.py` into single-responsibility modules: `db.py` (WAL init once + `PRAGMA user_version=4` incremental migrations + `BEGIN IMMEDIATE` + `PRAGMA foreign_keys=ON`), `tokenizer.py`, `search.py` (multi-column FTS5 `header_tokens`/`body_tokens` with zero per-hit re-tokenization + pluggable `Reranker` Protocol), `logger.py` (stdlib `RotatingFileHandler` JSONL logging, strict MCP stdout purity), and thin `store.py` facade.
  - Hardened P0 blockers: MCP export path whitelist (`Path.resolve()` + `os.path.commonpath`), PID+UUID atomic mirror writes with unlimited export, single-transaction TOCTOU-safe `observe()`, Sidecar edit-by-ID + `PUT /api/memories/<id>` + 400/500 separation + `reqSeq` polling guard, static UI asset split (`static/{index.html,style.css,app.js}`), and host path sanitization.
  - Decoupled Antigravity hooks and sidecar manifest under `adapters/antigravity/` (with `install.sh` updated), added `LICENSE` (MIT), `.github/workflows/ci.yml` (Python 3.9/3.12 + `ruff`), 16-process concurrency stress tests, and `benchmarks/stress_and_eval.py` (100/1k/10k latency breakdown + 200-query independent hold-out blind evaluation).
  - Added PEP 621 `pyproject.toml` (zero third-party dependencies, Python 3.9+) exposing `memory-vault-mcp`, `memory-vault-ui`, and `memory-vault-cli`.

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
