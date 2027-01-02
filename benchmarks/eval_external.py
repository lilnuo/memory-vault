#!/usr/bin/env python3
"""Reproducible external public benchmark harness for Memory Vault (LoCoMo & LongMemEval-S).

Core script uses 100% Python 3.9+ stdlib. Optional `--semantic` lazily imports
`FastEmbedProvider` / `SqliteVecRetriever` (install via `pip install "memory-vault[semantic]"`).

Examples:
    python3 benchmarks/eval_external.py --locomo /path/to/locomo10.json
    python3 benchmarks/eval_external.py --longmemeval /path/to/longmemeval_s_cleaned.json
    python3 benchmarks/eval_external.py --locomo /path/to/locomo10.json --semantic --model BAAI/bge-small-en-v1.5
"""
from __future__ import annotations

import argparse
import array
import json
import math
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_vault.db import sync_fts  # noqa: E402
from memory_vault.search import is_contextually_relevant, reciprocal_rank_fusion  # noqa: E402
from memory_vault.store import MemoryStore  # noqa: E402


def _normalize_dia_ids(raw_evidence: Any) -> Set[str]:
    out: Set[str] = set()
    if isinstance(raw_evidence, list):
        for item in raw_evidence:
            for part in re.split(r"[;,\s]+", str(item).strip()):
                if part:
                    out.add(part.upper())
    elif isinstance(raw_evidence, str):
        for part in re.split(r"[;,\s]+", raw_evidence.strip()):
            if part:
                out.add(part.upper())
    return out


def _bulk_insert(
    store: MemoryStore,
    rows: List[Tuple[str, str, str, str]],
    vecs: Optional[List[List[float]]] = None,
    model_label: str = "",
) -> None:
    now = "2027-01-01T00:00:00Z"
    with store._connect(immediate=True) as conn:
        if vecs is not None:
            from memory_vault.semantic import ensure_embeddings_table

            ensure_embeddings_table(conn)
        for idx, (key, title, content, tags) in enumerate(rows):
            cur = conn.execute(
                "INSERT INTO memories(key, category, scope, title, content, evidence, tags, importance, created_at, updated_at) "
                "VALUES (?, 'context', 'global', ?, ?, '', ?, 3, ?, ?)",
                (key, title, content, tags, now, now),
            )
            rid = int(cur.lastrowid)
            sync_fts(conn, rid, key, title, content, tags, "context", "")
            if vecs is not None:
                vec = vecs[idx]
                blob = array.array("f", vec).tobytes()
                conn.execute(
                    "INSERT INTO memory_embeddings(memory_id, model, dim, vec, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (rid, model_label, len(vec), blob, now),
                )


def _ndcg_at_k(ranked_ids: List[str], relevant: Set[str], k: int = 5) -> float:
    if not relevant:
        return 0.0
    dcg = 0.0
    seen: Set[str] = set()
    for i, doc_id in enumerate(ranked_ids[:k]):
        if doc_id in relevant and doc_id not in seen:
            dcg += 1.0 / math.log2(i + 2)
            seen.add(doc_id)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_hits))
    return (dcg / idcg) if idcg > 0 else 0.0


def _score_ranked(ranked_ids: List[str], gold: Set[str]) -> Dict[str, float]:
    dedup: List[str] = []
    seen: Set[str] = set()
    for x in ranked_ids:
        if x not in seen:
            dedup.append(x)
            seen.add(x)
    first_rank = 0
    for idx, x in enumerate(dedup, start=1):
        if x in gold:
            first_rank = idx
            break
    return {
        "r1": 1.0 if (first_rank and first_rank <= 1) else 0.0,
        "r3": 1.0 if (first_rank and first_rank <= 3) else 0.0,
        "r5": 1.0 if (first_rank and first_rank <= 5) else 0.0,
        "r10": 1.0 if (first_rank and first_rank <= 10) else 0.0,
        "all5": 1.0 if gold and gold.issubset(set(dedup[:5])) else 0.0,
        "mrr": (1.0 / first_rank) if first_rank else 0.0,
        "ndcg5": _ndcg_at_k(dedup, gold, 5),
    }


def _agg(items: List[Dict[str, float]]) -> Dict[str, Any]:
    n = len(items)
    if not n:
        return {"n": 0}
    return {
        "n": n,
        "R@1": round(sum(x["r1"] for x in items) / n * 100, 1),
        "R@3": round(sum(x["r3"] for x in items) / n * 100, 1),
        "R@5": round(sum(x["r5"] for x in items) / n * 100, 1),
        "R@10": round(sum(x["r10"] for x in items) / n * 100, 1),
        "All@5": round(sum(x["all5"] for x in items) / n * 100, 1),
        "MRR": round(sum(x["mrr"] for x in items) / n, 3),
        "NDCG@5": round(sum(x["ndcg5"] for x in items) / n, 3),
    }


class _CachedProvider:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.model_name = inner.model_name
        self.dimension = inner.dimension
        self._cache: Dict[str, List[float]] = {}

    def warm(self, texts: List[str], batch_size: int = 64) -> None:
        missing = [t for t in dict.fromkeys(texts) if t not in self._cache]
        for i in range(0, len(missing), batch_size):
            chunk = missing[i : i + batch_size]
            for t, v in zip(chunk, self._inner.embed(chunk)):
                self._cache[t] = v

    def embed(self, texts: Any) -> List[List[float]]:
        missing = [t for t in texts if t not in self._cache]
        if missing:
            for t, v in zip(missing, self._inner.embed(missing)):
                self._cache[t] = v
        return [self._cache[t] for t in texts]


def eval_locomo(path: Path, *, mode: str = "observations", provider: Any = None, retriever: Any = None) -> Dict[str, Any]:
    t0 = time.time()
    data = json.loads(path.read_text(encoding="utf-8"))
    modes = ("fts5", "semantic", "hybrid_rrf") if retriever is not None else ("fts5",)
    per_mode_all: Dict[str, List[Dict[str, float]]] = {m: [] for m in modes}
    per_mode_cat: Dict[str, Dict[int, List[Dict[str, float]]]] = {m: defaultdict(list) for m in modes}
    cat5_fp: Dict[str, int] = {m: 0 for m in modes}
    cat5_total = 0

    for sample in data:
        conv = sample["conversation"]
        rows: List[Tuple[str, str, str, str]] = []
        emb_texts: List[str] = []
        obs_dia_map: Dict[str, List[str]] = {}
        if mode == "turns":
            sess_nums = sorted(int(k.split("_")[1]) for k in conv.keys() if re.fullmatch(r"session_\d+", k))
            for sn in sess_nums:
                dt = str(conv.get(f"session_{sn}_date_time") or "")
                for turn in conv.get(f"session_{sn}", []):
                    dia_id = str(turn["dia_id"]).strip().upper()
                    spk = str(turn.get("speaker") or "")
                    txt = str(turn.get("text") or "").strip()
                    cap = str(turn.get("blip_caption") or "").strip()
                    if cap:
                        txt = f"{txt} [Image: {cap}]".strip()
                    if not txt:
                        continue
                    title = f"{spk} ({dt})"
                    rows.append((f"dia.{dia_id.lower()}", title, txt, spk.lower()))
                    emb_texts.append(f"{title}\n{txt}")
        else:
            idx_c = 0
            for sk, spk_map in (sample.get("observation") or {}).items():
                if not isinstance(spk_map, dict):
                    continue
                sn_m = re.search(r"session_(\d+)", sk)
                dt = str(conv.get(f"session_{sn_m.group(1)}_date_time") or "") if sn_m else ""
                for spk, entries in spk_map.items():
                    if not isinstance(entries, list):
                        continue
                    for pair in entries:
                        if not isinstance(pair, list) or len(pair) < 2:
                            continue
                        text, ref = str(pair[0]).strip(), str(pair[1]).strip()
                        if not text:
                            continue
                        idx_c += 1
                        k = f"obs.{idx_c:04d}"
                        title = f"{spk} ({dt})"
                        rows.append((k, title, text, spk.lower()))
                        emb_texts.append(f"{title}\n{text}")
                        obs_dia_map[k] = sorted(_normalize_dia_ids(ref))

        vecs: Optional[List[List[float]]] = None
        if provider is not None:
            provider.warm(emb_texts + [str(qa["question"]) for qa in sample["qa"]], batch_size=64)
            vecs = provider.embed(emb_texts)

        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(db_path=Path(td) / "loc.db", auto_mirror=False)
            _bulk_insert(store, rows, vecs, provider.model_name if provider is not None else "")
            with store._connect() as conn:
                for qa in sample["qa"]:
                    cat = int(qa["category"])
                    q = str(qa["question"])
                    lex_hits = store.search(q, limit=20, drop_stopwords=True, record_hits=False)
                    hit_map: Dict[str, List[Dict[str, Any]]] = {"fts5": lex_hits}
                    if retriever is not None:
                        sem_hits = retriever.retrieve(conn, q, limit=20)
                        hit_map["semantic"] = sem_hits
                        hit_map["hybrid_rrf"] = reciprocal_rank_fusion(lex_hits, sem_hits)[:20]
                    if cat == 5:
                        cat5_total += 1
                        for m in modes:
                            if any(is_contextually_relevant(h) for h in hit_map[m][:3]):
                                cat5_fp[m] += 1
                        continue
                    gold = _normalize_dia_ids(qa.get("evidence"))
                    if not gold:
                        continue
                    for m in modes:
                        if mode == "turns":
                            ranked = [str(h["key"])[4:].upper() for h in hit_map[m] if h.get("key")]
                        else:
                            ranked = []
                            for h in hit_map[m]:
                                ranked.extend(obs_dia_map.get(str(h.get("key") or ""), []))
                        sc = _score_ranked(ranked, gold)
                        per_mode_all[m].append(sc)
                        per_mode_cat[m][cat].append(sc)

    out: Dict[str, Any] = {"mode": mode, "elapsed_sec": round(time.time() - t0, 2)}
    for m in modes:
        out[m] = {
            "overall": _agg(per_mode_all[m]),
            "by_category": {f"cat{c}": _agg(per_mode_cat[m][c]) for c in sorted(per_mode_cat[m])},
            "cat5_fpr_pct": round(cat5_fp[m] / cat5_total * 100, 1) if cat5_total else 0.0,
        }
    return out


def eval_longmemeval(
    path: Path,
    *,
    question_type: Optional[str] = None,
    provider: Any = None,
    retriever: Any = None,
) -> Dict[str, Any]:
    t0 = time.time()
    data = json.loads(path.read_text(encoding="utf-8"))
    if question_type:
        data = [q for q in data if q.get("question_type") == question_type]
    modes = ("fts5", "semantic", "hybrid_rrf") if retriever is not None else ("fts5",)
    per_mode_all: Dict[str, List[Dict[str, float]]] = {m: [] for m in modes}
    per_mode_type: Dict[str, Dict[str, List[Dict[str, float]]]] = {m: defaultdict(list) for m in modes}
    abs_fp: Dict[str, int] = {m: 0 for m in modes}
    abs_total = 0

    sess_text: Dict[str, str] = {}
    sess_emb: Dict[str, str] = {}
    for qobj in data:
        for sid, dt, turns in zip(qobj["haystack_session_ids"], qobj["haystack_dates"], qobj["haystack_sessions"]):
            if sid in sess_text:
                continue
            sess_text[sid] = "\n".join(
                f"{t.get('role','')}: {str(t.get('content') or '').strip()}" for t in turns if t.get("content")
            )
            if provider is not None:
                u_parts = [str(t.get("content") or "").strip() for t in turns if t.get("role") == "user" and t.get("content")]
                a_parts = [str(t.get("content") or "").strip()[:240] for t in turns if t.get("role") == "assistant" and t.get("content")]
                sess_emb[sid] = f"Session {dt}\n" + "\n".join(u_parts[:6] + a_parts[:3])[:1600]

    if provider is not None:
        provider.warm(list(sess_emb.values()) + [str(q["question"]) for q in data], batch_size=32)

    for qobj in data:
        qid = str(qobj["question_id"])
        qtype = str(qobj["question_type"])
        q = str(qobj["question"])
        is_abs = qid.endswith("_abs")
        gold = set(str(x) for x in (qobj.get("answer_session_ids") or []))
        rows: List[Tuple[str, str, str, str]] = []
        emb_texts: List[str] = []
        sid_lookup: Dict[str, str] = {}
        for idx_s, (sid, dt) in enumerate(zip(qobj["haystack_session_ids"], qobj["haystack_dates"])):
            txt = sess_text.get(sid, "")
            if not txt:
                continue
            k = f"s.{idx_s:03d}.{sid.lower()}"
            sid_lookup[k] = sid
            rows.append((k, f"Session {dt}", txt, ""))
            if provider is not None:
                emb_texts.append(sess_emb[sid])

        vecs = provider.embed(emb_texts) if provider is not None else None
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(db_path=Path(td) / "lme.db", auto_mirror=False)
            _bulk_insert(store, rows, vecs, provider.model_name if provider is not None else "")
            with store._connect() as conn:
                lex_hits = store.search(q, limit=20, drop_stopwords=True, record_hits=False)
                hit_map: Dict[str, List[Dict[str, Any]]] = {"fts5": lex_hits}
                if retriever is not None:
                    sem_hits = retriever.retrieve(conn, q, limit=20)
                    hit_map["semantic"] = sem_hits
                    hit_map["hybrid_rrf"] = reciprocal_rank_fusion(lex_hits, sem_hits)[:20]

        if is_abs:
            abs_total += 1
            for m in modes:
                if any(is_contextually_relevant(h) for h in hit_map[m][:3]):
                    abs_fp[m] += 1
            continue

        for m in modes:
            ranked = [sid_lookup.get(str(h.get("key") or ""), "") for h in hit_map[m]]
            sc = _score_ranked(ranked, gold)
            per_mode_all[m].append(sc)
            per_mode_type[m][qtype].append(sc)

    out: Dict[str, Any] = {"question_type": question_type or "all", "elapsed_sec": round(time.time() - t0, 2)}
    for m in modes:
        out[m] = {
            "overall": _agg(per_mode_all[m]),
            "by_type": {t: _agg(per_mode_type[m][t]) for t in sorted(per_mode_type[m])},
            "abs_fpr_pct": round(abs_fp[m] / abs_total * 100, 1) if abs_total else 0.0,
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Run external public memory benchmarks against Memory Vault.")
    parser.add_argument("--locomo", type=str, default=None, help="Path to locomo10.json")
    parser.add_argument("--locomo-mode", choices=["turns", "observations"], default="observations")
    parser.add_argument("--longmemeval", type=str, default=None, help="Path to longmemeval_s_cleaned.json")
    parser.add_argument("--question-type", type=str, default=None, help="Filter LongMemEval question_type")
    parser.add_argument("--semantic", action="store_true", help="Enable optional FastEmbedProvider + SqliteVecRetriever ablation")
    parser.add_argument("--model", type=str, default="BAAI/bge-small-en-v1.5", help="FastEmbed model name")
    parser.add_argument("--out", type=str, default=None, help="Optional JSON output path")
    args = parser.parse_args()

    if not args.locomo and not args.longmemeval:
        parser.error("Provide at least one of --locomo or --longmemeval.")

    provider = None
    retriever = None
    if args.semantic:
        from memory_vault.semantic import FastEmbedProvider, SqliteVecRetriever

        inner = FastEmbedProvider(model_name=args.model)
        provider = _CachedProvider(inner)
        retriever = SqliteVecRetriever(provider, model_label=inner.model_name, min_score=0.25)

    report: Dict[str, Any] = {}
    if args.locomo:
        report["locomo"] = eval_locomo(Path(args.locomo), mode=args.locomo_mode, provider=provider, retriever=retriever)
    if args.longmemeval:
        report["longmemeval_s"] = eval_longmemeval(
            Path(args.longmemeval),
            question_type=args.question_type,
            provider=provider,
            retriever=retriever,
        )

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
