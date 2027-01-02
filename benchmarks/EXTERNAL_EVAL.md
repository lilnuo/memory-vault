# External Public Benchmarks & Optional Semantic Hybrid Ablation

All results below were measured honestly against unmodified external public datasets (**LongMemEval-S** ICLR 2025, **LoCoMo** Snap Research, and the **200-query bilingual hold-out blind set**), comparing the **zero-dependency SQLite FTS5 core** against optional local ONNX embeddings (`fastembed`, `SqliteVecRetriever`).

Reproduce using [eval_external.py](./eval_external.py) (`pip install "memory-vault[semantic]"` for `--semantic`):

```bash
python3 benchmarks/eval_external.py --longmemeval /path/to/longmemeval_s_cleaned.json
python3 benchmarks/eval_external.py --locomo /path/to/locomo10.json --locomo-mode observations --semantic
```

> **Note on `sqlite-vec` runtime**: On macOS Python builds compiled without `enable_load_extension`, `SqliteVecRetriever` automatically falls back to exact pure-Python cosine similarity over L2-normalized `array('f')` BLOBs with strict `model` + `dim` isolation.

---

## 1. LongMemEval-S (All 500 Haystack Questions, Session-Level Indexing)

Zero-dependency **FTS5 (`drop_stopwords=True`)** after English stopword hardening (`cefae61`):

| Question Type | `n` | R@1 | R@3 | R@5 | R@10 | All@5 | MRR | NDCG@5 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `knowledge-update` | 72 | **98.6%** | **100.0%** | **100.0%** | **100.0%** | 97.2% | **0.993** | 0.980 |
| `single-session-assistant` | 56 | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **100.0%** | **1.000** | **1.000** |
| `single-session-user` | 64 | **93.8%** | **98.4%** | **100.0%** | **100.0%** | **100.0%** | **0.961** | 0.971 |
| `multi-session` | 121 | 89.3% | 96.7% | 98.3% | 98.3% | 67.8% | 0.929 | 0.846 |
| `temporal-reasoning` | 127 | 81.9% | 93.7% | 94.5% | 97.6% | 78.0% | 0.880 | 0.852 |
| `single-session-preference` | 30 | **50.0%** | 73.3% | 80.0% | 93.3% | 80.0% | **0.616** | 0.648 |
| **Overall (470 answerable)** | 470 | **88.1%** | **95.5%** | **96.8%** | **98.5%** | **84.0%** | **0.919** | **0.891** |
| **Abstention (`_abs`) PreInvocation FPR** | 30 | — | — | — | — | — | — | **83.3%** (25/30) |

### Controlled Semantic Ablation on Hardest Slice (`single-session-preference`, `n = 30`, 1,400 unique sessions, `BAAI/bge-small-en-v1.5`)

| Retrieval Path | R@1 | R@3 | R@5 | R@10 | MRR | NDCG@5 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **FTS5 only** (zero-dep core) | 50.0% | 73.3% | 80.0% | 93.3% | 0.621 | 0.648 |
| **Hybrid RRF** (FTS5 + `bge-small-en-v1.5`) | 56.7% | **83.3%** | **86.7%** | **96.7%** | 0.718 | 0.743 |
| **Semantic only** (`bge-small-en-v1.5`) | **73.3%** | **83.3%** | **86.7%** | 93.3% | **0.801** | **0.811** |

---

## 2. LoCoMo (10 Long Conversations, 1,986 QA Pairs, Observation-Level, `BAAI/bge-small-en-v1.5`)

| Retrieval Path | Overall R@1 | Overall R@5 | Overall R@10 | All@5 | MRR | `cat1` Multi-Hop R@5 | `cat2` Temporal R@1 | `cat3` Open-Domain R@5 | Cat5 Abstention FPR |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **FTS5 only** (zero-dep core) | 37.6% | 55.4% | 61.9% | 43.9% | 0.457 | 48.9% | 48.3% | 34.8% | 89.5% |
| **Hybrid RRF** (FTS5 + `bge-small-en-v1.5`) | 43.3% | 63.2% | 71.7% | 50.0% | 0.524 | 61.7% | 58.3% | 42.4% | 89.7% |
| **Semantic only** (`bge-small-en-v1.5`) | **46.0%** | **66.5%** | **72.5%** | **52.8%** | **0.550** | **69.1%** | **60.7%** | **48.9%** | **69.7%** |

---

## 3. 200-Query Bilingual Hold-Out Blind Set (`BAAI/bge-small-zh-v1.5`)

| Slice | FTS5 Only (R@5 / MRR / FPR) | Semantic Only | Hybrid RRF |
| :--- | :---: | :---: | :---: |
| `exact_error_codes` (40 pos) | **100.0% / 1.000** | 100.0% / 0.963 | **100.0% / 1.000** |
| `zh_paraphrases` (40 pos) | **100.0% / 0.988** | 97.5% / 0.921 | **100.0% / 0.988** |
| `negation_and_contrast` (20 pos / 20 neg) | **100.0% / 1.000 / 0.0%** | 95.0% / 0.950 / 0.0% | **100.0% / 0.975 / 0.0%** |
| `abstract_zero_overlap` (40 pos) | 87.5% / 0.735 | 85.0% / 0.704 | **90.0% / 0.798** |
| `generic_chatter_noise` (40 neg) | **0.0%** (0/40) | **0.0%** (0/40) | **0.0%** (0/40) |

### Observed Cosine Score Distribution (`BAAI/bge-small-zh-v1.5`)

- **Positives**: `zh_paraphrases` p50 **0.7204** / max 0.8360; `abstract_zero_overlap` p50 **0.6272** / max 0.7471.
- **Negatives**: `negation_and_contrast` max **0.6635** (p90 0.6616); `generic_chatter_noise` max **0.6406** (p90 0.6030).
- The existing `is_contextually_relevant()` threshold of **`semantic_score >= 0.72`** sits cleanly above all measured negative maxima (`0.6635`), preserving **0.0% FPR** with zero calibration churn needed.

---

## 4. Engineering Takeaway: When to Enable Optional Semantic Retrieval

- **Coding/debugging exact error codes & bilingual technical notes**: Zero-dependency **FTS5** wins or ties (`100.0%` R@5, `1.000` MRR, `0.0%` FPR, ~3–6 ms latency, zero model download).
- **Abstract paraphrases, multi-hop reasoning & low-overlap personal preferences**: Opt in to **`SqliteVecRetriever`** (`fastembed` / Ollama). On LoCoMo observations it lifts `cat1` multi-hop R@5 **+20.2 pp** (`48.9% -> 69.1%`), and on LongMemEval-S `single-session-preference` it lifts R@1 **+23.3 pp** (`50.0% -> 73.3%`) while Hybrid RRF hits **96.7% R@10**.
- **Unresolved boundary**: Full-transcript abstention (`_abs` / `cat5`) remains high under lexical-OR matching (`83.3%` / `89.5%`) when long questions share generic topical nouns with chat haystacks. Production Memory Vault avoids this in daily coding workflows by storing distilled notes (not raw transcripts) and enforcing strict PreInvocation gating.
