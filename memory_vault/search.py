"""Multi-column FTS5 search engine, pluggable Reranker protocol, and free-text similarity recall."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from memory_vault.db import row_to_dict
from memory_vault.facets import compute_text_similarity
from memory_vault.tokenizer import (
    GENERIC_CONTEXT_TERMS,
    VALID_CATEGORIES,
    _days_since,
    count_independent_terms,
    extract_negated_terms,
    extract_query_terms,
    normalize_scope,
    quote_fts_term,
    resolve_effective_home,
)

_HEADER_KEY_PREFIX_NOISE = {"ho", "pitfall", "pref", "decision", "context", "auto", "scale", "adr", "doc"}


@runtime_checkable
class Retriever(Protocol):
    """Dual-path semantic retriever protocol fused alongside FTS5 via Reciprocal Rank Fusion (RRF).

    Unlike post-retrieval `Reranker`, a `Retriever` can recall memories with zero literal token
    overlap even when FTS5 returns an empty candidate list.
    """

    def retrieve(
        self,
        conn: sqlite3.Connection,
        query: str,
        *,
        category: Optional[str] = None,
        scopes: Optional[Sequence[str]] = None,
        include_global: bool = True,
        include_child_scopes: bool = False,
        exclude_ids: Optional[Iterable[int]] = None,
        include_archived: bool = False,
        include_superseded: bool = False,
        limit: int = 12,
    ) -> List[Dict[str, Any]]:
        ...


def reciprocal_rank_fusion(
    lexical_candidates: Sequence[Dict[str, Any]],
    semantic_candidates: Sequence[Dict[str, Any]],
    *,
    rrf_k: int = 60,
    lexical_weight: float = 1.0,
    semantic_weight: float = 1.0,
) -> List[Dict[str, Any]]:
    """Fuse lexical (FTS5) and semantic candidate lists via Reciprocal Rank Fusion (RRF)."""
    merged: Dict[int, Dict[str, Any]] = {}
    scores: Dict[int, float] = {}
    sources: Dict[int, List[str]] = {}
    k = max(1, int(rrf_k))

    for rank, item in enumerate(lexical_candidates, start=1):
        mid = int(item["id"])
        rec = dict(item)
        merged[mid] = rec
        scores[mid] = scores.get(mid, 0.0) + lexical_weight / (k + rank)
        sources.setdefault(mid, [])
        if "lexical" not in sources[mid]:
            sources[mid].append("lexical")

    for rank, item in enumerate(semantic_candidates, start=1):
        mid = int(item["id"])
        if mid not in merged:
            merged[mid] = dict(item)
        else:
            merged[mid]["semantic_score"] = item.get("semantic_score", 0.0)
        scores[mid] = scores.get(mid, 0.0) + semantic_weight / (k + rank)
        sources.setdefault(mid, [])
        if "semantic" not in sources[mid]:
            sources[mid].append("semantic")

    fused: List[Dict[str, Any]] = []
    for mid, rec in merged.items():
        rec["rrf_score"] = round(scores[mid], 6)
        rec["retrieval_sources"] = sources[mid]
        rec["rank_score"] = round(scores[mid] + int(rec.get("importance", 3)) * 1e-4, 6)
        fused.append(rec)

    fused.sort(
        key=lambda r: (
            r["rrf_score"],
            float(r.get("semantic_score", 0.0)),
            int(r.get("importance", 3)),
            str(r.get("updated_at", "")),
        ),
        reverse=True,
    )
    return fused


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
        norm_scopes = {normalize_scope(s) for s in scopes} if scopes else set()
        for item in candidates:
            specific_count = int(item.get("specific_match_count", 0))
            match_count = int(item.get("match_count", 0))
            header_hits = len(item.get("header_specific_hits") or [])
            bm25_score = float(item.get("bm25", 0.0))

            age_days = _days_since(item.get("last_accessed_at") or item.get("updated_at"), ref_now)
            recency_bonus = 0.6 if int(item["importance"]) >= 5 else (0.6 / (1.0 + age_days / 90.0))
            hit_bonus = min(0.8, math.log1p(max(0, int(item.get("hit_count", 0)))) * 0.3)
            if norm_scopes and item["scope"] != "global":
                scope_bonus = 0.55 if item["scope"] in norm_scopes else 0.40
            else:
                scope_bonus = 0.0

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


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def build_scope_filter_clause(
    scopes: Optional[Sequence[str]],
    *,
    include_global: bool = True,
    include_child_scopes: bool = False,
) -> Tuple[str, List[Any]]:
    if not scopes:
        return "", []
    normalized: List[str] = []
    for s in scopes:
        ns = normalize_scope(s)
        if ns not in normalized:
            normalized.append(ns)
    exact_scopes = list(normalized)
    if include_global and "global" not in exact_scopes:
        exact_scopes.append("global")

    placeholders = ",".join("?" for _ in exact_scopes)
    clauses: List[str] = [f"m.scope IN ({placeholders})"]
    params: List[Any] = list(exact_scopes)

    if include_child_scopes:
        home = resolve_effective_home()
        for ns in normalized:
            if ns == "global":
                continue
            p = Path(ns)
            if p == Path("/") or (home is not None and p == home):
                continue
            # Only descend from non-Git parent workspace folders, never across sibling repos.
            if (p / ".git").exists():
                continue
            prefix = _escape_like(ns.rstrip("/"))
            if prefix:
                clauses.append("m.scope LIKE ? ESCAPE '\\'")
                params.append(f"{prefix}/%")

    if len(clauses) == 1:
        return clauses[0], params
    return f"({' OR '.join(clauses)})", params


def search_in_conn(
    conn: sqlite3.Connection,
    query: str,
    *,
    category: Optional[str] = None,
    scopes: Optional[Sequence[str]] = None,
    include_global: bool = True,
    include_child_scopes: bool = False,
    limit: int = 8,
    drop_stopwords: bool = False,
    exclude_ids: Optional[Iterable[int]] = None,
    include_archived: bool = False,
    include_superseded: bool = False,
    record_hits: bool = True,
    reranker: Optional[Reranker] = None,
) -> List[Dict[str, Any]]:
    """Query multi-column FTS5 (`header_tokens` weight 2.0, `body_tokens` weight 1.0)
    and read pre-tokenized columns directly without re-running `tokenize_for_index()` per hit.
    """
    raw_terms = extract_query_terms(query, drop_stopwords=drop_stopwords)
    if not raw_terms:
        return []

    terms = raw_terms
    if drop_stopwords:
        negated = extract_negated_terms(query)
        if negated:
            filtered = [t for t in raw_terms if t not in negated]
            if filtered:
                terms = filtered

    fts_query = " OR ".join(quote_fts_term(t) for t in terms)
    clauses: List[str] = ["memories_fts MATCH ?"]
    params: List[Any] = [fts_query]

    if not include_archived:
        clauses.append("m.archived_at IS NULL")
    if not include_superseded:
        clauses.append("m.superseded_by IS NULL")
        clauses.append("m.valid_until IS NULL")

    if category:
        cat = category.strip().lower()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category '{category}'")
        clauses.append("m.category = ?")
        params.append(cat)

    scope_sql, scope_params = build_scope_filter_clause(
        scopes,
        include_global=include_global,
        include_child_scopes=include_child_scopes,
    )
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
        unmatched_query_idents = sorted(
            t for t in term_set
            if t.isascii() and len(t) >= 3 and not t.isdigit() and t not in GENERIC_CONTEXT_TERMS and t not in doc_tokens
        )
        unmatched_header_idents = sorted(
            t for t in header_tokens
            if (
                t.isascii()
                and len(t) >= 3
                and not t.isdigit()
                and "." not in t
                and t not in GENERIC_CONTEXT_TERMS
                and t not in _HEADER_KEY_PREFIX_NOISE
                and t not in term_set
            )
        )
        item["matched_terms"] = matched_terms
        item["specific_matched_terms"] = specific_terms
        item["header_specific_hits"] = header_specific_hits
        item["match_count"] = len(matched_terms)
        item["specific_match_count"] = len(specific_terms)
        item["independent_specific_count"] = count_independent_terms(specific_terms, query)
        item["unmatched_query_idents"] = unmatched_query_idents
        item["unmatched_header_idents"] = unmatched_header_idents
        item["retrieval_sources"] = ["lexical"]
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


def hybrid_search_in_conn(
    conn: sqlite3.Connection,
    query: str,
    *,
    retriever: Retriever,
    category: Optional[str] = None,
    scopes: Optional[Sequence[str]] = None,
    include_global: bool = True,
    include_child_scopes: bool = False,
    limit: int = 8,
    drop_stopwords: bool = False,
    exclude_ids: Optional[Iterable[int]] = None,
    include_archived: bool = False,
    include_superseded: bool = False,
    reranker: Optional[Reranker] = None,
) -> List[Dict[str, Any]]:
    """Run true dual-path retrieval (FTS5 lexical + pluggable semantic `Retriever`) fused via RRF."""
    pool_limit = max(int(limit) * 2, 12)
    lexical = search_in_conn(
        conn,
        query,
        category=category,
        scopes=scopes,
        include_global=include_global,
        include_child_scopes=include_child_scopes,
        limit=pool_limit,
        drop_stopwords=drop_stopwords,
        exclude_ids=exclude_ids,
        include_archived=include_archived,
        include_superseded=include_superseded,
        record_hits=False,
        reranker=reranker,
    )
    semantic = retriever.retrieve(
        conn,
        query,
        category=category,
        scopes=scopes,
        include_global=include_global,
        include_child_scopes=include_child_scopes,
        exclude_ids=exclude_ids,
        include_archived=include_archived,
        include_superseded=include_superseded,
        limit=pool_limit,
    )
    fused = reciprocal_rank_fusion(lexical, semantic)
    return fused[: max(1, min(50, int(limit)))]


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


def list_memories_in_conn(
    conn: sqlite3.Connection,
    *,
    category: Optional[str] = None,
    scopes: Optional[Sequence[str]] = None,
    include_global: bool = True,
    include_child_scopes: bool = False,
    min_importance: int = 1,
    only_auto: bool = False,
    include_archived: bool = False,
    only_archived: bool = False,
    include_superseded: bool = False,
    limit: Optional[int] = 30,
) -> List[Dict[str, Any]]:
    clauses: List[str] = ["m.importance >= ?"]
    params: List[Any] = [max(1, min(5, int(min_importance)))]

    if only_archived:
        clauses.append("m.archived_at IS NOT NULL")
    elif not include_archived:
        clauses.append("m.archived_at IS NULL")

    if not only_archived and not include_superseded:
        clauses.append("m.superseded_by IS NULL")
        clauses.append("m.valid_until IS NULL")

    if category:
        cat = category.strip().lower()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category '{category}'")
        clauses.append("m.category = ?")
        params.append(cat)

    if only_auto:
        clauses.append("(',' || m.tags || ',') LIKE '%,auto-captured,%'")

    scope_sql, scope_params = build_scope_filter_clause(
        scopes,
        include_global=include_global,
        include_child_scopes=include_child_scopes,
    )
    if scope_sql:
        clauses.append(scope_sql)
        params.extend(scope_params)

    where = " AND ".join(clauses)
    order_sql = (
        "m.archived_at DESC, m.importance DESC, m.updated_at DESC"
        if only_archived
        else "CASE WHEN m.scope != 'global' THEN 0 ELSE 1 END, m.importance DESC, m.updated_at DESC"
    )
    limit_sql = ""
    if limit is not None:
        limit_sql = "LIMIT ?"
        params.append(max(1, min(2000, int(limit))))

    rows = conn.execute(
        f"SELECT m.* FROM memories m WHERE {where} ORDER BY {order_sql} {limit_sql}",
        params,
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def select_startup_bundle(
    candidates: List[Dict[str, Any]],
    *,
    max_pinned: int = 8,
    max_index: int = 20,
    max_chars: int = 2200,
    now_dt: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    ref_now = now_dt or datetime.now(timezone.utc)
    cat_order = {"preference": 0, "pitfall": 1, "decision": 2, "context": 3}

    def sort_key(m: Dict[str, Any]) -> Tuple[Any, ...]:
        age = _days_since(m["last_accessed_at"] or m["updated_at"], ref_now)
        decay = 1.0 / (1.0 + age / 90.0)
        scope_bonus = 1.0 if m["scope"] != "global" else 0.0
        score = m["importance"] * 2.0 + scope_bonus + decay + min(1.0, math.log1p(m["hit_count"]) * 0.3)
        return (-score, cat_order.get(m["category"], 9), -int(m["id"]))

    def is_auto(m: Dict[str, Any]) -> bool:
        return "auto-captured" in (m.get("tags") or [])

    pinned_pool = sorted([m for m in candidates if m["importance"] >= 5], key=sort_key)
    index_pool = sorted(
        [
            m
            for m in candidates
            if m["importance"] == 4 or (m["importance"] == 3 and m["scope"] != "global" and not is_auto(m))
        ],
        key=sort_key,
    )

    pinned_full: List[Dict[str, Any]] = []
    used_chars = 0
    for item in pinned_pool:
        if len(pinned_full) >= max_pinned:
            break
        entry_len = len(item["title"]) + len(item["content"]) + 60
        if pinned_full and used_chars + entry_len > max_chars:
            index_pool.insert(0, item)
            continue
        pinned_full.append(item)
        used_chars += entry_len

    indexed: List[Dict[str, Any]] = []
    seen_ids = {m["id"] for m in pinned_full}
    for item in index_pool:
        if item["id"] in seen_ids:
            continue
        if len(indexed) >= max_index:
            break
        line_len = len(item["title"]) + 45
        if used_chars + line_len > max_chars + 900:
            break
        indexed.append(item)
        seen_ids.add(item["id"])
        used_chars += line_len

    return pinned_full, indexed


def is_contextually_relevant(item: Dict[str, Any]) -> bool:
    """Require concrete domain/topic alignment rather than generic words or cross-stack collisions."""
    sources = item.get("retrieval_sources") or ["lexical"]
    if "semantic" in sources and float(item.get("semantic_score", 0.0)) >= 0.72:
        return True

    specific = item.get("specific_matched_terms") or []
    header_specific = item.get("header_specific_hits") or []
    if not specific:
        return False

    indep = int(item.get("independent_specific_count", len(specific)))
    if indep <= 0:
        return False
    # 2+ independent specific concepts (after merging overlapping CJK bigrams like 找不+不到).
    if indep >= 2:
        return True

    # Single independent specific term: must hit title/tags/key AND pass cross-stack conflict guard.
    only_term = specific[0]
    is_latin_ident = only_term.isascii() and len(only_term) >= 3
    if not (header_specific and (is_latin_ident or int(item.get("match_count", 0)) >= 2)):
        return False

    unmatched_q = item.get("unmatched_query_idents") or []
    unmatched_h = item.get("unmatched_header_idents") or []
    if len(unmatched_q) >= 2 and len(unmatched_h) >= 1:
        return False
    return True
