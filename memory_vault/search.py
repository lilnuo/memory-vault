"""Multi-column FTS5 search engine, pluggable Reranker protocol, and free-text similarity recall."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from memory_vault.db import row_to_dict
from memory_vault.facets import compute_text_similarity
from memory_vault.tokenizer import (
    GENERIC_CONTEXT_TERMS,
    VALID_CATEGORIES,
    _days_since,
    extract_query_terms,
    normalize_scope,
    quote_fts_term,
)


@runtime_checkable
class Reranker(Protocol):
    """Pluggable reranking protocol.

    Default implementation is zero-dependency `BigramDecayReranker`. External integrators can
    inject a local ONNX Embedding + Reciprocal Rank Fusion (RRF) reranker via
    `MemoryStore(reranker=MyOnnxRrfReranker())` without altering the zero-dep core.
    """

    def rerank(
        self,
        query: str,
        terms: Sequence[str],
        candidates: List[Dict[str, Any]],
        *,
        scopes: Optional[Sequence[str]] = None,
        now_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        ...


class BigramDecayReranker:
    """Zero-dependency default reranker combining weighted FTS5 BM25, header boosts,
    specific-term matching, scope locality, 90-day recency decay, and hit-count log bonus.
    """

    def rerank(
        self,
        query: str,
        terms: Sequence[str],
        candidates: List[Dict[str, Any]],
        *,
        scopes: Optional[Sequence[str]] = None,
        now_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        ref_now = now_dt or datetime.now(timezone.utc)
        for item in candidates:
            specific_count = int(item.get("specific_match_count", 0))
            match_count = int(item.get("match_count", 0))
            header_hits = len(item.get("header_specific_hits") or [])
            bm25_score = float(item.get("bm25", 0.0))

            age_days = _days_since(item.get("last_accessed_at") or item.get("updated_at"), ref_now)
            recency_bonus = 0.6 if int(item["importance"]) >= 5 else (0.6 / (1.0 + age_days / 90.0))
            hit_bonus = min(0.8, math.log1p(max(0, int(item.get("hit_count", 0)))) * 0.3)
            scope_bonus = 0.55 if (scopes and item["scope"] != "global") else 0.0

            item["rank_score"] = (
                specific_count * 2.4
                + (match_count - specific_count) * 0.6
                + header_hits * 1.2
                + (int(item["importance"]) - 3) * 0.4
                + scope_bonus
                + recency_bonus
                + hit_bonus
                - bm25_score * 0.25
            )

        candidates.sort(key=lambda r: (r["rank_score"], r["importance"], r["updated_at"]), reverse=True)
        return candidates


DEFAULT_RERANKER = BigramDecayReranker()


def build_scope_filter_clause(
    scopes: Optional[Sequence[str]],
    *,
    include_global: bool = True,
) -> Tuple[str, List[Any]]:
    if not scopes:
        return "", []
    normalized: List[str] = []
    for s in scopes:
        ns = normalize_scope(s)
        if ns not in normalized:
            normalized.append(ns)
    if include_global and "global" not in normalized:
        normalized.append("global")
    placeholders = ",".join("?" for _ in normalized)
    return f"m.scope IN ({placeholders})", normalized


def search_in_conn(
    conn: sqlite3.Connection,
    query: str,
    *,
    category: Optional[str] = None,
    scopes: Optional[Sequence[str]] = None,
    include_global: bool = True,
    limit: int = 8,
    drop_stopwords: bool = False,
    exclude_ids: Optional[Iterable[int]] = None,
    include_archived: bool = False,
    record_hits: bool = True,
    reranker: Optional[Reranker] = None,
) -> List[Dict[str, Any]]:
    """Query multi-column FTS5 (`header_tokens` weight 2.0, `body_tokens` weight 1.0)
    and read pre-tokenized columns directly without re-running `tokenize_for_index()` per hit.
    """
    terms = extract_query_terms(query, drop_stopwords=drop_stopwords)
    if not terms:
        return []

    fts_query = " OR ".join(quote_fts_term(t) for t in terms)
    clauses: List[str] = ["memories_fts MATCH ?"]
    params: List[Any] = [fts_query]

    if not include_archived:
        clauses.append("m.archived_at IS NULL")

    if category:
        cat = category.strip().lower()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category '{category}'")
        clauses.append("m.category = ?")
        params.append(cat)

    scope_sql, scope_params = build_scope_filter_clause(scopes, include_global=include_global)
    if scope_sql:
        clauses.append(scope_sql)
        params.extend(scope_params)

    excl = [int(i) for i in (exclude_ids or [])]
    if excl:
        placeholders = ",".join("?" for _ in excl)
        clauses.append(f"m.id NOT IN ({placeholders})")
        params.extend(excl)

    where = " AND ".join(clauses)
    fetch_limit = max(12, int(limit) * 3)
    params.append(fetch_limit)

    rows = conn.execute(
        f"""
        SELECT
            m.*,
            memories_fts.header_tokens AS fts_header_tokens,
            memories_fts.body_tokens AS fts_body_tokens,
            bm25(memories_fts, 0.0, 2.0, 1.0) AS bm25_score
        FROM memories_fts
        JOIN memories m ON m.id = memories_fts.memory_id
        WHERE {where}
        ORDER BY bm25_score ASC, m.importance DESC, m.updated_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()

    candidates: List[Dict[str, Any]] = []
    term_set = set(terms)
    for row in rows:
        item = row_to_dict(row)
        # Read pre-tokenized FTS5 columns directly — zero regex re-tokenization per hit.
        header_tokens = set((row["fts_header_tokens"] or "").split())
        body_tokens = set((row["fts_body_tokens"] or "").split())
        doc_tokens = header_tokens | body_tokens

        matched_terms = sorted(term_set.intersection(doc_tokens))
        specific_terms = [t for t in matched_terms if t not in GENERIC_CONTEXT_TERMS]
        header_specific_hits = [t for t in specific_terms if t in header_tokens]
        item["matched_terms"] = matched_terms
        item["specific_matched_terms"] = specific_terms
        item["header_specific_hits"] = header_specific_hits
        item["match_count"] = len(matched_terms)
        item["specific_match_count"] = len(specific_terms)
        item["bm25"] = float(row["bm25_score"])
        candidates.append(item)

    active_reranker = reranker or DEFAULT_RERANKER
    ranked = active_reranker.rerank(
        query,
        terms,
        candidates,
        scopes=scopes,
        now_dt=datetime.now(timezone.utc),
    )
    top = ranked[: max(1, min(50, int(limit)))]

    if record_hits and top:
        from memory_vault.tokenizer import utc_now_iso

        now = utc_now_iso()
        ids = [r["id"] for r in top]
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE memories SET hit_count = hit_count + 1, last_accessed_at = ? WHERE id IN ({placeholders})",
            [now, *ids],
        )
    return top


def find_similar_in_conn(
    conn: sqlite3.Connection,
    *,
    title: str,
    content: str,
    category: Optional[str] = None,
    scope: Optional[str] = None,
    include_global: bool = True,
    threshold: float = 0.58,
    exclude_id: Optional[int] = None,
    limit: int = 5,
    reranker: Optional[Reranker] = None,
) -> List[Dict[str, Any]]:
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title and not clean_content:
        return []

    scopes = [scope] if scope else None
    excl = [int(exclude_id)] if exclude_id is not None else None
    candidates = search_in_conn(
        conn,
        f"{clean_title} {clean_content}",
        category=category,
        scopes=scopes,
        include_global=include_global,
        limit=12,
        drop_stopwords=True,
        exclude_ids=excl,
        include_archived=False,
        record_hits=False,
        reranker=reranker,
    )
    scored: List[Dict[str, Any]] = []
    for cand in candidates:
        sim = compute_text_similarity(clean_title, clean_content, cand["title"], cand["content"])
        if sim >= float(threshold):
            entry = dict(cand)
            entry["similarity"] = round(sim, 3)
            scored.append(entry)
    scored.sort(key=lambda r: (r["similarity"], r["importance"], r["updated_at"]), reverse=True)
    return scored[: max(1, min(20, int(limit)))]
