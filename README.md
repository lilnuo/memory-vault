# Memory Vault — Local-First MCP Agent Memory Engine (`v1.4.1`)

A **zero-dependency**, local-first persistent memory engine for AI coding agents (**Claude Code**, **Cursor**, **Antigravity**, and any stdio **MCP client**). Built strictly on the Python 3.9+ standard library (`sqlite3` WAL + multi-column FTS5 + `RotatingFileHandler` + loopback HTTP Web UI) — installs in under 3 minutes with zero third-party packages, zero vector-DB ops, and zero extra LLM calls.

## System Architecture

```mermaid
flowchart TB
    subgraph Clients["MCP Clients & Adapters"]
        CC["Claude Code / Cursor / Generic MCP"] -->|"stdio JSON-RPC\nmemory-vault-mcp"| MCP["MCP Server\n(10 tools · strict stdout purity)"]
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
        TX["PRAGMA journal_mode=WAL (init once)\nPRAGMA foreign_keys=ON\nBEGIN IMMEDIATE Single-Conn Tx"] --> DB[("memories.db\nPRAGMA user_version=5")]
        TX -->|"PID+UUID .tmp +\nos.replace()"| MD["MEMORIES.md\n(Full Mirror)"]
        LOG["lib/logger.py\nRotatingFileHandler JSONL\n5 MB x 2"] -.-> DB
    end

    STORE --> ObsSM
    STORE --> Retrieval
    STORE --> Concurrency
```

### Modular Core Layout

- `memory_vault/db.py` (`lib/db.py`): SQLite WAL initialization, `PRAGMA user_version` incremental migrations (`v4` multi-column FTS5), `BEGIN IMMEDIATE` write-lock context manager, `PRAGMA foreign_keys=ON`.
- `memory_vault/tokenizer.py` (`lib/tokenizer.py`): CJK unigram/bigram + English subtoken indexing, two-tier stopword gating, storage-layer secret guard (`title` + `content` + `evidence`), prompt-injection tag neutralization, Git-root/worktree scope normalization (`$HOME` hard stop).
- `memory_vault/search.py` (`lib/search.py`): Multi-column FTS5 (`header_tokens`, `body_tokens`) reading pre-tokenized columns directly without per-hit regex re-tokenization, plus the pluggable `Reranker` Protocol (`BigramDecayReranker` default).
- `memory_vault/facets.py` (`lib/facets.py`): Temporary-qualifier filter, canonical developer facets, `pitfall`/`decision` evidence verification (`warn | stage | reject`), and weighted Dice/containment similarity scoring.
- `memory_vault/logger.py` (`lib/logger.py`): Stdlib `RotatingFileHandler` structured JSONL logger (`~/.gemini/memory-vault/memory-vault.log`, 5 MB × 2), strictly isolated from `stdout`.
- `memory_vault/observations.py`: SHA-256 tombstone guards and atomic two-stage observation pool state machine.
- `memory_vault/archive.py`: Cold auto-archiving lifecycle (`★5` exempt), purge/restore, vault stats, and strictly anonymized runtime reports.
- `memory_vault/mirror.py`: PID+UUID atomic Markdown mirror writes, export path whitelisting, and Markdown rendering.
- `memory_vault/store.py` (`lib/store.py`): Thin `MemoryStore` facade delegating to `db`, `tokenizer`, `search`, `observations`, `archive`, and `mirror`, with lock-upgrade-safe hit tracking and downward multi-repo parent scope queries.
- `memory_vault/sidecar.py` + `memory_vault/static/{index.html,style.css,app.js}`: Zero-build loopback Web UI with DNS-rebinding `Host` guard, timing-safe token auth, JSON CSRF guard, `reqSeq` out-of-order polling protection, and 400/500 error separation.
- `adapters/antigravity/`: Decoupled Antigravity plugin adapter (Lifecycle Hooks, Sidecar manifest, plugin metadata).

---

## 3-Minute Quick Start

### Install via `pip` / `uv` / `pipx` (Zero Runtime Dependencies, Python 3.9+)

```bash
pip install .
# or: uv tool install .  /  pipx install .

# 1. Verify SQLite FTS5, WAL, and schema v4 health
memory-vault-cli doctor

# 2. Print MCP configuration snippet for your client
memory-vault-cli client-config --client claude-code

# 3. Launch loopback Web UI (optional)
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

#### Antigravity Adapter (MCP + `SessionStart` / `PreInvocation` / `Stop` Hooks + Sidecar Pane)

```bash
chmod +x ./install.sh && ./install.sh
```

`install.sh` syncs the core engine and `adapters/antigravity/` into `~/.gemini/config/plugins/memory-vault` (override via `MEMORY_VAULT_INSTALL_DIR`).

---

## Pluggable `Reranker` Protocol (Extending to Local ONNX Embedding + RRF)

Zero-dependency FTS5 + `BigramDecayReranker` handles exact error codes and technical paraphrases in single-digit milliseconds, while pure zero-lexical-overlap queries remain an inherent ceiling of lexical retrieval (quantified honestly below). To fuse dense semantic embeddings without touching the storage or MCP layers, implement `memory_vault.search.Reranker`:

```python
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from memory_vault import MemoryStore

class OnnxRrfReranker:
    """Example: Reciprocal Rank Fusion over FTS5 BM25 rank + local ONNX cosine similarity."""
    def __init__(self, embed_fn, rrf_k: int = 60) -> None:
        self.embed = embed_fn
        self.rrf_k = rrf_k

    def rerank(
        self,
        query: str,
        terms: Sequence[str],
        candidates: List[Dict[str, Any]],
        *,
        scopes: Optional[Sequence[str]] = None,
        now_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        if not candidates:
            return candidates
        q_vec = self.embed(query)
        bm25_order = {c["id"]: i + 1 for i, c in enumerate(sorted(candidates, key=lambda x: x["bm25"]))}
        sem_scores = {c["id"]: float(q_vec @ self.embed(f"{c['title']} {c['content']}")) for c in candidates}
        sem_order = {cid: i + 1 for i, (cid, _) in enumerate(sorted(sem_scores.items(), key=lambda kv: kv[1], reverse=True))}
        for c in candidates:
            cid = c["id"]
            c["rank_score"] = 1.0 / (self.rrf_k + bm25_order[cid]) + 1.0 / (self.rrf_k + sem_order[cid])
        candidates.sort(key=lambda r: r["rank_score"], reverse=True)
        return candidates

# store = MemoryStore(reranker=OnnxRrfReranker(my_onnx_embed))
```

---

## Scale Stress Test & 200-Query Independent Hold-Out Blind Evaluation

Full reproducible methodology and raw JSON: **[benchmarks/STRESS_AND_EVAL.md](./benchmarks/STRESS_AND_EVAL.md)** (`python3 benchmarks/stress_and_eval.py`) and version evolution **[benchmarks/RESULTS.md](./benchmarks/RESULTS.md)** (`python3 benchmarks/eval_versions.py`).

### 1. In-Engine Search Latency vs. Python Hook Cold Start (`100` / `1,000` / `10,000` memories)

| Scale / Workload | P50 | P95 | P99 | Notes |
| :--- | :---: | :---: | :---: | :--- |
| In-engine `search()` — **100** memories | **2.04 ms** | 2.77 ms | 2.86 ms | Multi-column FTS5, zero per-hit re-tokenization |
| In-engine `search()` — **1,000** memories | **3.29 ms** | 4.67 ms | 4.96 ms | 100 queries per scale |
| In-engine `search()` — **10,000** memories | **9.40 ms** | 25.23 ms | 28.47 ms | Sub-10ms P50 at 10k scale |
| Subprocess Hook cold start (`1,000` vault) | **114–129 ms** | 119–172 ms | — | >90% is Python interpreter startup, not engine query |
| **16-process** concurrent R/W (`336 ops`) | **517.8 ops/s** | — | — | **0** `database is locked`, **0** errors (WAL + `BEGIN IMMEDIATE`) |

### 2. 200-Query Hold-Out Blind Set (Decoupled from `lib/facets.py` Rules)

| Blind-Test Slice (`40` queries each) | Recall@5 | MRR | FPR | Engineering Takeaway |
| :--- | :---: | :---: | :---: | :--- |
| Exact error codes & CLI signatures (`40` pos) | **100.0%** | **1.000** | — | Primary coding/debugging strength |
| Chinese paraphrases (`40` pos) | **100.0%** | **0.988** | — | CJK bigram + weighted technical identifiers |
| Negation & contrast (`20` pos / `20` neg) | **100.0%** | **1.000** | **40.0%** (8/20) | Lexical search matches negated anchor terms (e.g. "Nginx 以外") |
| Pure abstract zero-lexical-overlap (`40` pos) | **87.5%** | **0.735** | — | Honest lexical ceiling; solvable via `Reranker` ONNX+RRF |
| Generic conversational chatter (`40` neg) | — | — | **7.5%** (3/40) | Low noise under 2-tier PreInvocation gating |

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
