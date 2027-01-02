"""Tombstone guards and cross-conversation observation pool state machine."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

from memory_vault.facets import compute_text_similarity
from memory_vault.tokenizer import (
    VALID_CATEGORIES,
    contains_secret,
    content_hash,
    normalize_scope,
    normalize_tags,
    utc_now_iso,
)


def is_tombstoned_in_conn(conn: sqlite3.Connection, *texts: Optional[str]) -> bool:
    hashes = [content_hash(t) for t in texts if t and str(t).strip()]
    if not hashes:
        return False
    placeholders = ",".join("?" for _ in hashes)
    row = conn.execute(
        f"SELECT 1 FROM tombstones WHERE hash IN ({placeholders}) LIMIT 1",
        hashes,
    ).fetchone()
    return row is not None


def add_tombstone_in_conn(
    conn: sqlite3.Connection,
    text: str,
    preview: str = "",
    *,
    now_iso: Optional[str] = None,
) -> Optional[str]:
    clean = (text or "").strip()
    if not clean:
        return None
    digest = content_hash(clean)
    now = now_iso or utc_now_iso()
    label = (preview or clean)[:100]
    conn.execute(
        "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
        (digest, label, now),
    )
    return digest


def list_tombstones_in_conn(conn: sqlite3.Connection, limit: int = 100) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT hash, preview, created_at FROM tombstones ORDER BY created_at DESC LIMIT ?",
        (max(1, min(500, int(limit))),),
    ).fetchall()
    return [{"hash": r["hash"], "preview": r["preview"], "created_at": r["created_at"]} for r in rows]


def remove_tombstone_in_conn(conn: sqlite3.Connection, hash_str: str) -> bool:
    cur = conn.execute("DELETE FROM tombstones WHERE hash = ?", (hash_str.strip().lower(),))
    return cur.rowcount > 0


def obs_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        conv_ids = json.loads(row["conversation_ids"] or "[]")
    except Exception:  # noqa: BLE001
        conv_ids = []
    try:
        samples = json.loads(row["samples"] or "[]")
    except Exception:  # noqa: BLE001
        samples = []
    return {
        "id": row["id"],
        "facet_key": row["facet_key"],
        "category": row["category"],
        "scope": row["scope"],
        "title": row["title"],
        "content": row["content"],
        "tags": [t for t in (row["tags"] or "").split(",") if t],
        "evidence_count": int(row["evidence_count"]),
        "conversation_ids": conv_ids,
        "samples": samples,
        "status": row["status"],
        "promoted_memory_id": row["promoted_memory_id"],
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
    }


def observe_in_conn(
    conn: sqlite3.Connection,
    *,
    save_fn: Callable[..., Tuple[Dict[str, Any], str]],
    facet_key: str,
    category: str = "preference",
    title: str,
    content: str,
    scope: Optional[str] = "global",
    conversation_id: str = "default",
    sample: Optional[str] = None,
    tags: Optional[Any] = None,
    promote_threshold: int = 2,
    importance: int = 4,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Record a cross-conversation observation inside an active `BEGIN IMMEDIATE` transaction.

    Returns `(response_dict, promoted_memory_or_none)`.
    """
    cat = (category or "preference").strip().lower()
    if cat not in VALID_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'")
    clean_key = (facet_key or "").strip().lower()
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_key or not clean_title or not clean_content:
        raise ValueError("facet_key, title, and content are required")

    if contains_secret(f"{clean_title}\n{clean_content}\n{sample or ''}"):
        return {"action": "blocked_secret"}, None

    clean_scope = normalize_scope(scope)
    clean_tags = normalize_tags(tags)
    conv_id = str(conversation_id or "default").strip() or "default"
    sample_text = (sample or clean_content).strip()[:200]
    threshold = max(1, int(promote_threshold))
    now = utc_now_iso()

    if is_tombstoned_in_conn(conn, clean_content, clean_title if len(clean_title) >= 8 else None):
        return {"action": "skipped_tombstoned"}, None

    existing = conn.execute(
        "SELECT * FROM observations WHERE facet_key = ?",
        (clean_key,),
    ).fetchone()

    if existing is None and clean_key.startswith("obs."):
        cand_rows = conn.execute(
            "SELECT * FROM observations WHERE category = ? AND scope = ? "
            "AND status IN ('observing', 'promoted', 'dismissed') ORDER BY last_seen_at DESC LIMIT 80",
            (cat, clean_scope),
        ).fetchall()
        best_row = None
        best_sim = 0.0
        for cand in cand_rows:
            sim = compute_text_similarity(clean_title, clean_content, cand["title"], cand["content"])
            min_req = 0.72 if cand["status"] == "dismissed" else 0.56
            if sim >= min_req and sim > best_sim:
                best_sim = sim
                best_row = cand
        if best_row is not None:
            existing = best_row

    if existing is not None:
        if existing["status"] == "dismissed":
            return {"action": "skipped_dismissed", "observation": obs_row_to_dict(existing)}, None

        try:
            conv_ids = list(json.loads(existing["conversation_ids"] or "[]"))
        except Exception:  # noqa: BLE001
            conv_ids = []
        if conv_id not in conv_ids:
            conv_ids.append(conv_id)

        try:
            samples = list(json.loads(existing["samples"] or "[]"))
        except Exception:  # noqa: BLE001
            samples = []
        if sample_text and sample_text not in samples:
            samples.append(sample_text)
            samples = samples[-5:]

        merged_tags = normalize_tags(f"{existing['tags']},{clean_tags}")
        evidence_count = len(conv_ids)
        keep_title = existing["title"] if clean_key.startswith("obs.") else clean_title
        keep_content = existing["content"] if clean_key.startswith("obs.") else clean_content
        conn.execute(
            """
            UPDATE observations
            SET category = ?, scope = ?, title = ?, content = ?, tags = ?,
                evidence_count = ?, conversation_ids = ?, samples = ?, last_seen_at = ?
            WHERE id = ?
            """,
            (
                cat,
                clean_scope,
                keep_title,
                keep_content,
                merged_tags,
                evidence_count,
                json.dumps(conv_ids, ensure_ascii=False),
                json.dumps(samples, ensure_ascii=False),
                now,
                existing["id"],
            ),
        )
        obs_id = int(existing["id"])
        already_promoted = existing["status"] == "promoted"
    else:
        conv_ids = [conv_id]
        samples = [sample_text] if sample_text else []
        evidence_count = 1
        cur = conn.execute(
            """
            INSERT INTO observations(
                facet_key, category, scope, title, content, tags,
                evidence_count, conversation_ids, samples, status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'observing', ?, ?)
            """,
            (
                clean_key,
                cat,
                clean_scope,
                clean_title,
                clean_content,
                clean_tags,
                evidence_count,
                json.dumps(conv_ids, ensure_ascii=False),
                json.dumps(samples, ensure_ascii=False),
                now,
                now,
            ),
        )
        obs_id = int(cur.lastrowid)
        already_promoted = False

    row = conn.execute("SELECT * FROM observations WHERE id = ?", (obs_id,)).fetchone()
    obs = obs_row_to_dict(row)

    if obs["evidence_count"] >= threshold and not already_promoted:
        prom_tags = [t for t in obs["tags"] if t != "observed"]
        if "auto-promoted" not in prom_tags:
            prom_tags.append("auto-promoted")
        mem, mem_action = save_fn(
            conn,
            category=obs["category"],
            key=obs["facet_key"],
            title=obs["title"],
            content=obs["content"],
            scope=obs["scope"],
            tags=prom_tags,
            importance=importance,
            respect_tombstones=True,
            on_similar="merge",
        )
        if mem_action in ("created", "updated", "merged"):
            conn.execute(
                "UPDATE observations SET status = 'promoted', promoted_memory_id = ?, last_seen_at = ? WHERE id = ?",
                (mem["id"], utc_now_iso(), obs_id),
            )
            row = conn.execute("SELECT * FROM observations WHERE id = ?", (obs_id,)).fetchone()
            obs = obs_row_to_dict(row)
            return {"action": "promoted", "observation": obs, "memory": mem}, mem
        return {"action": "observing", "observation": obs}, None

    return {"action": "already_promoted" if already_promoted else "observing", "observation": obs}, None


def list_observations_in_conn(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = "observing",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(200, int(limit))))
    rows = conn.execute(
        f"SELECT * FROM observations {where} ORDER BY evidence_count DESC, last_seen_at DESC LIMIT ?",
        params,
    ).fetchall()
    return [obs_row_to_dict(r) for r in rows]


def promote_observation_in_conn(
    conn: sqlite3.Connection,
    *,
    obs_id: int,
    importance: int = 4,
    save_fn: Callable[..., Tuple[Dict[str, Any], str]],
) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
    if row is None:
        return None
    obs = obs_row_to_dict(row)
    tags = [t for t in obs["tags"] if t not in ("observed", "auto-captured")]
    mem, _ = save_fn(
        conn,
        category=obs["category"],
        key=obs["facet_key"],
        title=obs["title"],
        content=obs["content"],
        scope=obs["scope"],
        tags=tags,
        importance=importance,
        respect_tombstones=False,
    )
    conn.execute(
        "UPDATE observations SET status = 'promoted', promoted_memory_id = ?, last_seen_at = ? WHERE id = ?",
        (mem["id"], utc_now_iso(), int(obs_id)),
    )
    updated = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
    return {"observation": obs_row_to_dict(updated), "memory": mem}


def dismiss_observation_in_conn(
    conn: sqlite3.Connection,
    *,
    obs_id: int,
    forget: bool = True,
) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
    if row is None:
        return None
    now = utc_now_iso()
    conn.execute(
        "UPDATE observations SET status = 'dismissed', last_seen_at = ? WHERE id = ?",
        (now, int(obs_id)),
    )
    obs = obs_row_to_dict(conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone())
    if forget:
        add_tombstone_in_conn(conn, obs["content"], obs["title"][:100], now_iso=now)
        if len(obs["title"]) >= 8:
            add_tombstone_in_conn(conn, obs["title"], obs["title"][:100], now_iso=now)
    return obs
