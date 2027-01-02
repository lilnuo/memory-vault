# Memory Vault — Local-First MCP Agent Memory Engine (`v1.6.0`)

A **zero-dependency**, local-first persistent memory engine for AI coding agents (**Claude Code**, **Cursor**, **Antigravity**, and any stdio **MCP client**). Built strictly on the Python 3.9+ standard library (`sqlite3` WAL + multi-column FTS5 + `RotatingFileHandler` + loopback HTTP Web UI) — installs in under 3 minutes with zero required third-party packages, zero vector-DB ops, and zero extra LLM calls. Opt in to dense semantic recall anytime via `pip install "memory-vault[semantic]"` (`sqlite-vec` / `fastembed`) or the stdlib Ollama client.

## System Architecture

```mermaid
flowchart TB
    subgraph Clients["MCP Clients & Adapters"]
        CC["Claude Code / Cursor / Generic MCP"] -->|"stdio JSON-RPC\nmemory-vault-mcp"| MCP["MCP Server\n(10 tools · 5 resource URIs\nstrict stdout purity)"]
        AG["Antigravity Adapter\nadapters/antigravity/"] -.->|"SessionStart / PreInvocation\n/ detached Stop Hook"| STORE
        UI["Loopback Web UI\nmemory-vault-ui · 127.0.0.1\n(static HTML/CSS/JS, 0 build)"] --> STORE
        CLI["CLI\nmemory-vault-cli"] --> STORE
    end

    MCP --> STORE["MemoryStore Facade (lib/store.py)"]

    subgraph ObsSM["Two-Stage Observation Pool State Machine"]
        direction LR
        S1["Implicit Habit\n(0 prompt tokens)"] -->|"1st dialog\nobserve()"| S2["observing\n(evidence=1)"]
        S2 -->|"2nd distinct dialog\n(facet or bigram merge)"| S3["promoted\n(BEGIN IMMEDIATE)"]
        S2 -->|"dismiss + forget"| S4["dismissed +\nSHA-256 Tombstone"]
    end

    subgraph Retrieval["Multi-Column FTS5 & Pluggable Retrieval Pipeline"]
        direction LR
        Q["Query"] --> TOK["lib/tokenizer.py\nCJK Bigram + EN Subtokens\n2-Tier Stopword Gating"]
        TOK --> FTS["SQLite FTS5\n(header_tokens*2.0,\nbody_tokens*1.0)"]
        FTS --> RR["lib/search.py · Reranker Protocol\nDefault: BigramDecayReranker\nOptional: ONNX Embedding + RRF"]
    end

    subgraph Concurrency["Multi-Process Concurrency & Storage Boundary (lib/db.py)"]
        direction LR
        TX["PRAGMA journal_mode=WAL (init once)\nPRAGMA foreign_keys=ON\nBEGIN IMMEDIATE Single-Conn Tx"] --> DB[("memories.db\nPRAGMA user_version=6")]
        TX -->|"PID+UUID .tmp +\nos.replace()"| MD["MEMORIES.md\n(Full Mirror)"]
        LOG["lib/logger.py\nRotatingFileHandler JSONL\n5 MB x 2"] -.-> DB
    end

    STORE --> ObsSM
    STORE --> Retrieval
    STORE --> Concurrency
```

### Modular Core Layout

- `memory_vault/db.py` (`lib/db.py`): SQLite connection helpers, multi-column FTS5 sync, transactional CRUD/evolution operations, and re-exports from `migrations.py`.
- `memory_vault/migrations.py`: Schema DDL, `PRAGMA user_version=6` incremental migrations, and zero-write-lock `_is_schema_ready_readonly()`.
- `memory_vault/pitfall_extractor.py`: Shared pure pitfall extraction, symptom anchoring, ephemeral script typo guard, and bilingual coherence gating (reused by Antigravity & Claude Code hooks).
- `memory_vault/tokenizer.py` (`lib/tokenizer.py`): CJK unigram/bigram + English subtoken indexing, two-tier stopword gating, storage-layer secret guard (`title` + `content` + `evidence`), prompt-injection tag neutralization, Git-root/worktree scope normalization (`$HOME` hard stop).
- `memory_vault/search.py` (`lib/search.py`): Multi-column FTS5 (`header_tokens`, `body_tokens`), shared `is_contextually_relevant()` gating, pluggable `Reranker` Protocol, and dual-path `Retriever` RRF fusion.
- `memory_vault/facets.py` (`lib/facets.py`): Temporary-qualifier filter, canonical developer facets, `pitfall`/`decision` evidence verification (`warn | stage | reject`), and weighted Dice/containment similarity scoring.
- `memory_vault/logger.py` (`lib/logger.py`): Stdlib `RotatingFileHandler` structured JSONL logger (`~/.gemini/memory-vault/memory-vault.log`, 5 MB × 2), strictly isolated from `stdout`.
- `memory_vault/observations.py`: SHA-256 tombstone guards and atomic two-stage observation pool state machine.
- `memory_vault/archive.py`: Cold auto-archiving lifecycle (`★5` exempt), sleep-time `consolidate_in_conn()` duplicate merging, purge/restore, vault stats, and strictly anonymized runtime reports.
- `memory_vault/mirror.py`: `mirror.lock` hash-guarded bidirectional `MEMORIES.md` writes (`MEMORIES.vault.md` drift preview), `parse_markdown_entries()`, `sync_from_markdown_in_store()`, export path whitelisting, and Markdown rendering.
- `memory_vault/reflect.py`: Optional opt-in stdlib async extractor (`MEMORY_VAULT_REFLECT_PROVIDER=ollama|openai_compat`, disabled by default with zero network/token cost).
- `memory_vault/semantic.py`: Optional zero-import-cost dual-path `Retriever` (`OllamaEmbeddingProvider`, lazy `FastEmbedProvider`, `SqliteVecRetriever` with `sqlite-vec` acceleration + stdlib cosine fallback).
- `memory_vault/store.py` (`lib/store.py`): Thin `MemoryStore` facade delegating to `db`, `tokenizer`, `search`, `observations`, `archive`, and `mirror`, with lock-upgrade-safe hit separation (`inject_count` / `use_count`), bi-temporal `supersedes_id` / `valid_until` chains, and downward multi-repo parent scope queries.
- `memory_vault/sidecar.py` + `memory_vault/static/{index.html,style.css,app.js}`: Zero-build loopback Web UI with DNS-rebinding `Host` guard, timing-safe token auth, JSON CSRF guard, `reqSeq` out-of-order polling protection, and 400/500 error separation.
- `adapters/claude-code/`: First-class Claude Code lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `Stop` + JSONL collector) and setup snippet.
- `adapters/antigravity/`: Decoupled Antigravity plugin adapter (Lifecycle Hooks, Sidecar manifest, plugin metadata).

---

## 3-Minute Quick Start

### Install via `pip` / `uv` / `pipx` (Zero Runtime Dependencies, Python 3.9+)

```bash
pip install .
# or: uv tool install .  /  pipx install .

# 1. Verify SQLite FTS5, WAL, and schema v4 health
memory-vault-cli doctor

# 2. Print MCP configuration snippet for your client (add --with-hooks for Claude Code)
memory-vault-cli client-config --client claude-code --with-hooks

# 3. Sync manual MEMORIES.md edits back into SQLite or run sleep-time consolidation
memory-vault-cli sync-md --dry-run
memory-vault-cli consolidate --dry-run

# 4. Launch loopback Web UI (optional)
memory-vault-ui --port 8765
```

### Standard MCP Client Configuration

#### Claude Code (`~/.claude.json` or `.mcp.json`)

```json
{
  "mcpServers": {
    "memory-vault": {
      "command": "memory-vault-mcp",
      "args": []
    }
  }
}
```

#### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "memory-vault": {
      "command": "memory-vault-mcp",
      "args": []
    }
  }
}
```

#### Generic MCP Client (direct repo checkout, no install required)

```json
{
  "mcpServers": {
    "memory-vault": {
      "command": "python3",
      "args": ["/abs/path/to/memory-vault/server/mcp_server.py"]
    }
  }
}
```

#### Optional Async `reflect` Extractor (Default OFF)

By default, Memory Vault makes zero network or LLM calls. To opt in to background turn reflection via a local Ollama server or an OpenAI-compatible endpoint:

```bash
export MEMORY_VAULT_REFLECT_PROVIDER=ollama        # or openai_compat
export MEMORY_VAULT_REFLECT_MODEL=qwen2.5:7b
export MEMORY_VAULT_REFLECT_URL=http://127.0.0.1:11434/api/chat
export MEMORY_VAULT_REFLECT_API_KEY=""             # optional for openai_compat
export MEMORY_VAULT_REFLECT_MIN_CONFIDENCE=0.75    # clamped 0.5..1.0
```

Reflected items pass secret redaction, tombstone checks, confidence gating, and `evidence_policy="reject"` (`pitfall`/`decision`); preferences always route into the two-stage observation pool (`promote_threshold=2`).

#### MCP `resources`

The MCP server exposes read-only resources alongside its 10 tools:
- `memory://index` — compact Markdown index of active memories
- `memory://mirror` — full `MEMORIES.md` snapshot
- `memory://stats` — live vault statistics (JSON)
- `memory://item/{id}` — single memory + evolution chain by numeric ID or semantic key
- `memory://scope/{name}` — active memories for `global` or a project scope name/path

#### Antigravity Adapter (MCP + `SessionStart` / `PreInvocation` / `Stop` Hooks + Sidecar Pane)

```bash
chmod +x ./install.sh && ./install.sh
```

`install.sh` syncs the core engine and `adapters/antigravity/` into `~/.gemini/config/plugins/memory-vault` (override via `MEMORY_VAULT_INSTALL_DIR`).

---

## True Dual-Path `Retriever` Protocol (Optional `sqlite-vec` / Ollama Hybrid RRF)

Zero-dependency FTS5 + `BigramDecayReranker` handles exact error codes and technical paraphrases in single-digit milliseconds, while pure zero-lexical-overlap queries require dense retrieval that runs **in parallel** with FTS5 (even when FTS5 returns `[]`). Install optional accelerators via `pip install "memory-vault[semantic]"` or use the stdlib Ollama client:

```python
from memory_vault import MemoryStore
from memory_vault.semantic import OllamaEmbeddingProvider, SqliteVecRetriever

retriever = SqliteVecRetriever(OllamaEmbeddingProvider(model="nomic-embed-text"))
store = MemoryStore(retriever=retriever)
retriever.backfill(store)

# Pure zero-overlap semantic queries now fuse alongside FTS5 via Reciprocal Rank Fusion (RRF).
hits = store.search("线上跑批任务每天凌晨总是提前整整八个小时触发", drop_stopwords=True)
```

---

## Scale Stress Test & 200-Query Independent Hold-Out Blind Evaluation

Full reproducible methodology and raw JSON: **[benchmarks/STRESS_AND_EVAL.md](./benchmarks/STRESS_AND_EVAL.md)** (`python3 benchmarks/stress_and_eval.py`) and version evolution **[benchmarks/RESULTS.md](./benchmarks/RESULTS.md)** (`python3 benchmarks/eval_versions.py`).

### 1. In-Engine Search Latency vs. Python Hook Cold Start (`100` / `1,000` / `10,000` memories)

| Scale / Workload | P50 | P95 | P99 | Notes |
| :--- | :---: | :---: | :---: | :--- |
| In-engine `search()` — **100** memories | **2.67 ms** | 4.42 ms | 4.91 ms | Multi-column FTS5, zero per-hit re-tokenization |
| In-engine `search()` — **1,000** memories | **5.05 ms** | 7.81 ms | 8.89 ms | 100 queries per scale |
| In-engine `search()` — **10,000** memories | **11.85 ms** | 29.63 ms | 33.74 ms | 100 queries per scale |
| Subprocess Hook cold start (`1,000` vault) | **173–197 ms** | 224–248 ms | — | >90% is Python interpreter startup, not engine query |
| **16-process** concurrent R/W (`336 ops`) | **380.2 ops/s** | — | — | **0** `database is locked`, **0** errors (WAL + `BEGIN IMMEDIATE`) |

### 2. 200-Query Hold-Out Blind Set (Decoupled from `lib/facets.py` Rules)

| Blind-Test Slice (`40` queries each) | Recall@5 | MRR | FPR | Engineering Takeaway |
| :--- | :---: | :---: | :---: | :--- |
| Exact error codes & CLI signatures (`40` pos) | **100.0%** | **1.000** | — | Primary coding/debugging strength |
| Chinese paraphrases (`40` pos) | **100.0%** | **0.988** | — | CJK bigram + weighted technical identifiers |
| Negation & contrast (`20` pos / `20` neg) | **100.0%** | **1.000** | **0.0%** (0/20) | Down from 40.0% via negation filter + CJK dedup + cross-stack guard |
| Pure abstract zero-lexical-overlap (`40` pos) | **87.5%** | **0.735** | — | Lexical ceiling; solved via dual-path `Retriever` + `semantic.py` |
| Generic conversational chatter (`40` neg) | — | — | **0.0%** (0/40) | Down from 7.5% under tightened 2-tier PreInvocation gating |

---

## External Public Benchmarks & Optional Semantic Hybrid Ablation

Full reproducible harness & breakdowns: **[benchmarks/EXTERNAL_EVAL.md](./benchmarks/EXTERNAL_EVAL.md)** (`benchmarks/eval_external.py`).

| Public Benchmark | Zero-Dep FTS5 Core | Optional `bge-small` Hybrid RRF | Optional `bge-small` Semantic Only |
| :--- | :---: | :---: | :---: |
| **LongMemEval-S** (`470` answerable, all 6 types) | **R@1 88.1% · R@5 96.8% · R@10 98.5%** (MRR `0.919`) | — | — |
| └ `single-session-preference` (`30` hardest) | R@1 50.0% · R@5 80.0% · R@10 93.3% | R@1 56.7% · R@5 **86.7%** · R@10 **96.7%** | R@1 **73.3%** · R@5 **86.7%** · MRR **0.801** |
| **LoCoMo** (`1,536` ans QA, observations) | R@1 37.6% · R@5 55.4% · `cat1` R@5 48.9% | R@1 43.3% · R@5 63.2% · `cat1` R@5 61.7% | R@1 **46.0%** · R@5 **66.5%** · `cat1` R@5 **69.1%** |
| **200-Query Bilingual Blind Set** (`abstract_zero_overlap`) | R@5 87.5% · MRR 0.735 · **FPR 0.0%** | **R@5 90.0% · MRR 0.798 · FPR 0.0%** | R@5 85.0% · MRR 0.704 · **FPR 0.0%** |

- Cross-OS & polyglot stress suite: **14/14** pitfalls (Windows PowerShell/CRLF, Rust `E0382`/`E0433`, Go `DATA RACE`/`import cycle`, Java `UnsupportedClassVersionError`/`NPE`, TS `TS2307`, Node `ENOSPC`, Docker `exec format error`, Postgres `FATAL:`), **9/9** English facets, and safe Windows drive/UNC `normalize_scope()`.

---

## Development, Testing & CI

```bash
# Full test suite (Python 3.9 and 3.12, includes 16-process concurrency stress tests)
python3 -m unittest discover -s tests -v

# Lint check (configured in pyproject.toml)
ruff check .

# Export strictly anonymized stats from your live local vault
memory-vault-cli stats --anonymized --format markdown
```

Licensed under the [MIT License](./LICENSE). See [CHANGELOG.md](./CHANGELOG.md) for full release history.
