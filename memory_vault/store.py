"""Thin facade class `MemoryStore` orchestrating db, tokenizer, search, facets, and structured logging."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from memory_vault.db import init_schema, open_connection, row_to_dict, sync_fts
from memory_vault.facets import assess_evidence, compute_text_similarity
from memory_vault.logger import log_event
from memory_vault.search import (
    DEFAULT_RERANKER,
    BigramDecayReranker,
    Reranker,
    build_scope_filter_clause,
    find_similar_in_conn,
    search_in_conn,
)
from memory_vault.tokenizer import (  # noqa: F401 - re-exported for backward compatibility
    CJK_RE,
    GENERIC_CONTEXT_TERMS,
    INJECT_TAG_RE,
    SECRET_PATTERNS,
    STOPWORDS,
    SUBTOKEN_SPLIT_RE,
    TOKEN_SPLIT_RE,
    VALID_CATEGORIES,
    _days_since,
    _home_dir,
    contains_secret,
    content_hash,
    extract_query_terms,
    format_memories_for_injection,
    format_startup_bundle,
    get_db_path,
    neutralize_for_injection,
    normalize_scope,
    normalize_tags,
    quote_fts_term as _quote_fts_term,
    resolve_effective_home,
    resolve_git_root,
    tokenize_for_index,
    utc_now_iso,
)


class MemoryStore:
    def __init__(
        self,
        db_path: Optional[Path] = None,
        auto_mirror: bool = True,
        reranker: Optional[Reranker] = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve() if db_path else get_db_path()
        self.mirror_path = self.db_path.parent / "MEMORIES.md"
        self.auto_mirror = auto_mirror
        self.reranker: Reranker = reranker or DEFAULT_RERANKER
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        with open_connection(self.db_path, immediate=immediate) as conn:
            yield conn

    def _init_schema(self) -> None:
        init_schema(self.db_path)

    def _sync_fts(
        self,
        conn: sqlite3.Connection,
        row_id: int,
        key: Optional[str],
        title: str,
        content: str,
        tags: str,
        category: str,
        evidence: str = "",
    ) -> None:
        sync_fts(conn, row_id, key, title, content, tags, category, evidence)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return row_to_dict(row)

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM vault_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO vault_meta(key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    def _write_file_atomic(self, target_path: Path, text: str) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_name(f"{target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_text(text, encoding="utf-8")
            os.replace(str(tmp_path), str(target_path))
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _refresh_mirror_safe(self) -> None:
        if not self.auto_mirror:
            return
        try:
            md, _ = self.export_markdown(output_path=None)
            self._write_file_atomic(self.mirror_path, md)
        except Exception as exc:  # noqa: BLE001
            log_event(
                "mirror_refresh_failed",
                component="store",
                level=logging.WARNING,
                db_path=self.db_path,
                exc_info=True,
                error=str(exc),
                mirror_path=str(self.mirror_path),
            )

    @staticmethod
    def _is_tombstoned_in_conn(conn: sqlite3.Connection, *texts: Optional[str]) -> bool:
        hashes = [content_hash(t) for t in texts if t and str(t).strip()]
        if not hashes:
            return False
        placeholders = ",".join("?" for _ in hashes)
        row = conn.execute(
            f"SELECT 1 FROM tombstones WHERE hash IN ({placeholders}) LIMIT 1",
            hashes,
        ).fetchone()
        return row is not None

    def is_tombstoned(self, *texts: Optional[str]) -> bool:
        hashes = [content_hash(t) for t in texts if t and str(t).strip()]
        if not hashes:
            return False
        with self._connect() as conn:
            return self._is_tombstoned_in_conn(conn, *texts)

    def add_tombstone(self, text: str, preview: str = "") -> Optional[str]:
        clean = (text or "").strip()
        if not clean:
            return None
        digest = content_hash(clean)
        now = utc_now_iso()
        label = (preview or clean)[:100]
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                (digest, label, now),
            )
        return digest

    def list_tombstones(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT hash, preview, created_at FROM tombstones ORDER BY created_at DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
            return [{"hash": r["hash"], "preview": r["preview"], "created_at": r["created_at"]} for r in rows]

    def remove_tombstone(self, hash_str: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM tombstones WHERE hash = ?", (hash_str.strip().lower(),))
            return cur.rowcount > 0

    @staticmethod
    def _obs_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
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

    def observe(
        self,
        *,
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
    ) -> Dict[str, Any]:
        """Record a cross-conversation observation in the staging pool (0 prompt token cost).
        Promotes to formal `memories` inside one atomic `BEGIN IMMEDIATE` transaction.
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
            return {"action": "blocked_secret"}

        clean_scope = normalize_scope(scope)
        clean_tags = normalize_tags(tags)
        conv_id = str(conversation_id or "default").strip() or "default"
        sample_text = (sample or clean_content).strip()[:200]
        threshold = max(1, int(promote_threshold))
        now = utc_now_iso()

        promoted_mem: Optional[Dict[str, Any]] = None
        response: Dict[str, Any]

        with self._connect(immediate=True) as conn:
            if self._is_tombstoned_in_conn(conn, clean_content, clean_title if len(clean_title) >= 8 else None):
                return {"action": "skipped_tombstoned"}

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
                    return {"action": "skipped_dismissed", "observation": self._obs_row_to_dict(existing)}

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
            obs = self._obs_row_to_dict(row)

            if obs["evidence_count"] >= threshold and not already_promoted:
                prom_tags = [t for t in obs["tags"] if t != "observed"]
                if "auto-promoted" not in prom_tags:
                    prom_tags.append("auto-promoted")
                mem, mem_action = self._save_in_conn(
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
                    obs = self._obs_row_to_dict(row)
                    promoted_mem = mem
                    response = {"action": "promoted", "observation": obs, "memory": mem}
                else:
                    response = {"action": "observing", "observation": obs}
            else:
                response = {"action": "already_promoted" if already_promoted else "observing", "observation": obs}

        if promoted_mem is not None:
            self._refresh_mirror_safe()
        return response

    def list_observations(self, *, status: Optional[str] = "observing", limit: int = 50) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM observations {where} ORDER BY evidence_count DESC, last_seen_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._obs_row_to_dict(r) for r in rows]

    def promote_observation(self, *, obs_id: int, importance: int = 4) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
            if row is None:
                return None
            obs = self._obs_row_to_dict(row)
            tags = [t for t in obs["tags"] if t not in ("observed", "auto-captured")]
            mem, _ = self._save_in_conn(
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
            result = {"observation": self._obs_row_to_dict(updated), "memory": mem}
        self._refresh_mirror_safe()
        return result

    def dismiss_observation(self, *, obs_id: int, forget: bool = True) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone()
            if row is None:
                return None
            now = utc_now_iso()
            conn.execute(
                "UPDATE observations SET status = 'dismissed', last_seen_at = ? WHERE id = ?",
                (now, int(obs_id)),
            )
            obs = self._obs_row_to_dict(conn.execute("SELECT * FROM observations WHERE id = ?", (int(obs_id),)).fetchone())
            if forget:
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                    (content_hash(obs["content"]), obs["title"][:100], now),
                )
                if len(obs["title"]) >= 8:
                    conn.execute(
                        "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                        (content_hash(obs["title"]), obs["title"][:100], now),
                    )
        return obs

    def find_similar(
        self,
        *,
        title: str,
        content: str,
        category: Optional[str] = None,
        scope: Optional[str] = None,
        include_global: bool = True,
        threshold: float = 0.58,
        exclude_id: Optional[int] = None,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return find_similar_in_conn(
                conn,
                title=title,
                content=content,
                category=category,
                scope=scope,
                include_global=include_global,
                threshold=threshold,
                exclude_id=exclude_id,
                limit=limit,
                reranker=self.reranker,
            )

    def _save_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        category: str,
        title: str,
        content: str,
        scope: Optional[str] = "global",
        key: Optional[str] = None,
        memory_id: Optional[int] = None,
        tags: Optional[Any] = None,
        importance: int = 3,
        evidence: Optional[str] = None,
        respect_tombstones: bool = False,
        on_similar: str = "ignore",
        similarity_threshold: float = 0.58,
        protected: Optional[bool] = None,
        source_doc: Optional[str] = None,
        revision: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        allow_protected_update: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        cat = (category or "").strip().lower()
        clean_title = (title or "").strip()
        clean_content = (content or "").strip()
        ev_text = (evidence or "").strip()[:500] if evidence is not None else ""
        c_hash = content_hash(clean_content)
        t_hash = content_hash(clean_title) if len(clean_title) >= 8 else ""

        if respect_tombstones and self._is_tombstoned_in_conn(conn, clean_content, clean_title if len(clean_title) >= 8 else None):
            return {"skipped": True, "reason": "tombstoned", "title": clean_title}, "skipped"

        clean_scope = normalize_scope(scope)
        clean_key = (key or "").strip().lower() or None
        clean_tags = normalize_tags(tags)
        clean_imp = max(1, min(5, int(importance)))
        sim_mode = (on_similar or "ignore").strip().lower()
        clean_source = (source_doc or "").strip() if source_doc is not None else None
        clean_rev = (revision or "").strip() if revision is not None else None
        clean_idem = (idempotency_key or "").strip() or None
        now = utc_now_iso()

        if clean_idem:
            idem_row = conn.execute(
                "SELECT * FROM memories WHERE idempotency_key = ?",
                (clean_idem,),
            ).fetchone()
            if idem_row is not None:
                return self._row_to_dict(idem_row), "idempotent_hit"

        if not respect_tombstones:
            hashes_to_clear = [h for h in (c_hash, t_hash) if h]
            if hashes_to_clear:
                conn.execute(
                    f"DELETE FROM tombstones WHERE hash IN ({','.join('?' for _ in hashes_to_clear)})",
                    hashes_to_clear,
                )

        existing = None
        if memory_id is not None:
            existing = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
            if existing is None:
                raise ValueError(f"Memory #{int(memory_id)} not found")
        if existing is None and clean_key:
            existing = conn.execute("SELECT * FROM memories WHERE key = ?", (clean_key,)).fetchone()
        if existing is None:
            existing = conn.execute(
                "SELECT * FROM memories WHERE scope = ? AND category = ? AND lower(title) = lower(?)",
                (clean_scope, cat, clean_title),
            ).fetchone()

        if existing is not None:
            if respect_tombstones and existing["archived_at"]:
                return {"skipped": True, "reason": "archived", "title": clean_title}, "skipped"

            existing_protected = bool(existing["protected"]) if "protected" in existing.keys() else False
            existing_source = (existing["source_doc"] or "") if "source_doc" in existing.keys() else ""
            existing_rev = (existing["revision"] or "") if "revision" in existing.keys() else ""
            existing_idem = existing["idempotency_key"] if "idempotency_key" in existing.keys() else None

            if existing_protected and not allow_protected_update:
                has_new_rev = bool(clean_rev and clean_rev != existing_rev)
                same_source_ok = (not existing_source) or (not clean_source) or (clean_source == existing_source)
                if not (has_new_rev and same_source_ok):
                    return {
                        "blocked": True,
                        "reason": "protected_memory",
                        "id": int(existing["id"]),
                        "key": existing["key"],
                        "title": existing["title"],
                        "source_doc": existing_source,
                        "revision": existing_rev,
                    }, "blocked_protected"

            row_id = int(existing["id"])
            merged_key = clean_key if memory_id is not None else (clean_key or existing["key"])
            merged_evidence = existing["evidence"] if evidence is None else ev_text
            if protected is None:
                merged_protected = 1 if existing_protected else 0
            elif existing_protected and not allow_protected_update:
                merged_protected = 1
            else:
                merged_protected = 1 if protected else 0
            merged_source = existing_source if clean_source is None else (clean_source or existing_source)
            merged_rev = existing_rev if clean_rev is None else (clean_rev or existing_rev)
            merged_idem = clean_idem or existing_idem
            conn.execute(
                """
                UPDATE memories
                SET key = ?, category = ?, scope = ?, title = ?, content = ?,
                    evidence = ?, tags = ?, importance = ?, updated_at = ?, archived_at = NULL,
                    protected = ?, source_doc = ?, revision = ?, idempotency_key = ?
                WHERE id = ?
                """,
                (
                    merged_key, cat, clean_scope, clean_title, clean_content,
                    merged_evidence, clean_tags, clean_imp, now,
                    merged_protected, merged_source, merged_rev, merged_idem, row_id,
                ),
            )
            self._sync_fts(conn, row_id, merged_key, clean_title, clean_content, clean_tags, cat, merged_evidence)
            action = "updated"
        else:
            similar_matches: List[Dict[str, Any]] = []
            if sim_mode in ("merge", "conflict"):
                similar_matches = find_similar_in_conn(
                    conn,
                    title=clean_title,
                    content=clean_content,
                    category=cat,
                    scope=clean_scope,
                    include_global=(clean_scope != "global"),
                    threshold=similarity_threshold,
                    limit=5,
                    reranker=self.reranker,
                )

            same_scope_sim = [m for m in similar_matches if m["scope"] == clean_scope or m["scope"] == "global"]
            if sim_mode == "conflict" and same_scope_sim:
                return {
                    "conflict": True,
                    "reason": "similar_memory_exists",
                    "title": clean_title,
                    "similar": [
                        {
                            "id": m["id"],
                            "key": m["key"],
                            "title": m["title"],
                            "scope": m["scope"],
                            "importance": m["importance"],
                            "similarity": m["similarity"],
                        }
                        for m in same_scope_sim[:3]
                    ],
                }, "conflict"

            merge_target = None
            if sim_mode == "merge" and same_scope_sim:
                same_exact = [m for m in same_scope_sim if m["scope"] == clean_scope]
                cand = same_exact[0] if same_exact else (same_scope_sim[0] if clean_scope == "global" else None)
                if cand is not None:
                    merge_target = conn.execute("SELECT * FROM memories WHERE id = ?", (int(cand["id"]),)).fetchone()

            if merge_target is not None:
                mt_protected = bool(merge_target["protected"]) if "protected" in merge_target.keys() else False
                if mt_protected and not allow_protected_update:
                    return {
                        "blocked": True,
                        "reason": "protected_memory",
                        "id": int(merge_target["id"]),
                        "key": merge_target["key"],
                        "title": merge_target["title"],
                        "source_doc": (merge_target["source_doc"] or "") if "source_doc" in merge_target.keys() else "",
                        "revision": (merge_target["revision"] or "") if "revision" in merge_target.keys() else "",
                    }, "blocked_protected"
                row_id = int(merge_target["id"])
                merged_key = merge_target["key"] or clean_key
                merged_imp = max(int(merge_target["importance"]), clean_imp)
                existing_tags_list = [t for t in (merge_target["tags"] or "").split(",") if t]
                incoming_tags_list = [t for t in clean_tags.split(",") if t]
                existing_is_curated = "auto-captured" not in existing_tags_list
                incoming_is_auto = "auto-captured" in incoming_tags_list
                combined_tags = list(existing_tags_list)
                for t in incoming_tags_list:
                    if t == "auto-captured" and existing_is_curated:
                        continue
                    if t not in combined_tags:
                        combined_tags.append(t)
                merged_tags = ",".join(combined_tags)

                old_ev = (merge_target["evidence"] or "").strip()
                if old_ev and ev_text and ev_text.lower() not in old_ev.lower():
                    merged_evidence = f"{old_ev} | {ev_text}"[:500]
                else:
                    merged_evidence = old_ev or ev_text

                norm_old = re.sub(r"\s+", " ", (merge_target["content"] or "").strip().lower())
                norm_new = re.sub(r"\s+", " ", clean_content.lower())
                target_is_redline = int(merge_target["importance"]) >= 5 and clean_imp < 5
                if target_is_redline or (existing_is_curated and incoming_is_auto):
                    merged_title = merge_target["title"]
                    merged_content = merge_target["content"]
                elif norm_new in norm_old:
                    merged_title = merge_target["title"]
                    merged_content = merge_target["content"]
                elif norm_old in norm_new:
                    merged_title = clean_title
                    merged_content = clean_content
                else:
                    merged_title = merge_target["title"]
                    merged_content = clean_content if len(clean_content) >= len(merge_target["content"]) else merge_target["content"]

                conn.execute(
                    """
                    UPDATE memories
                    SET key = ?, title = ?, content = ?, evidence = ?, tags = ?,
                        importance = ?, updated_at = ?, archived_at = NULL
                    WHERE id = ?
                    """,
                    (merged_key, merged_title, merged_content, merged_evidence, merged_tags, merged_imp, now, row_id),
                )
                self._sync_fts(conn, row_id, merged_key, merged_title, merged_content, merged_tags, merge_target["category"], merged_evidence)
                action = "merged"
            else:
                cur = conn.execute(
                    """
                    INSERT INTO memories(
                        key, category, scope, title, content, evidence, tags, importance,
                        created_at, updated_at, protected, source_doc, revision, idempotency_key
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_key, cat, clean_scope, clean_title, clean_content, ev_text, clean_tags, clean_imp,
                        now, now, 1 if protected else 0, clean_source or "", clean_rev or "", clean_idem,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._sync_fts(conn, row_id, clean_key, clean_title, clean_content, clean_tags, cat, ev_text)
                action = "created"

        row = conn.execute("SELECT * FROM memories WHERE id = ?", (row_id,)).fetchone()
        return self._row_to_dict(row), action

    def save(
        self,
        *,
        category: str,
        title: str,
        content: str,
        scope: Optional[str] = "global",
        key: Optional[str] = None,
        memory_id: Optional[int] = None,
        tags: Optional[Any] = None,
        importance: int = 3,
        evidence: Optional[str] = None,
        respect_tombstones: bool = False,
        evidence_policy: str = "warn",
        on_similar: str = "ignore",
        similarity_threshold: float = 0.58,
        conversation_id: str = "default",
        protected: Optional[bool] = None,
        source_doc: Optional[str] = None,
        revision: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        allow_protected_update: bool = False,
    ) -> Tuple[Dict[str, Any], str]:
        cat = (category or "").strip().lower()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"Invalid category '{category}'. Must be one of: {', '.join(VALID_CATEGORIES)}")
        clean_title = (title or "").strip()
        clean_content = (content or "").strip()
        if not clean_title:
            raise ValueError("title is required")
        if not clean_content:
            raise ValueError("content is required")

        ev_text = (evidence or "").strip()[:500] if evidence is not None else ""
        if contains_secret(f"{clean_title}\n{clean_content}\n{ev_text}"):
            raise ValueError("Refused to save memory: detected potential secret or credential pattern.")

        ev_policy = (evidence_policy or "warn").strip().lower()
        ev_check = assess_evidence(cat, clean_title, clean_content, ev_text)
        if cat in ("pitfall", "decision") and not ev_check["grounded"]:
            if ev_policy == "reject":
                return {
                    "skipped": True,
                    "reason": "insufficient_evidence",
                    "detail": ev_check["reason"],
                    "title": clean_title,
                }, "skipped"
            if ev_policy == "stage":
                clean_scope = normalize_scope(scope)
                clean_key = (key or "").strip().lower() or None
                clean_tags = normalize_tags(tags)
                clean_imp = max(1, min(5, int(importance)))
                digest = hashlib.sha1(f"{cat}:{clean_title}:{clean_content}".lower().encode("utf-8")).hexdigest()[:10]
                stage_key = clean_key or f"obs.{cat}.{digest}"
                stage_tags = normalize_tags(f"{clean_tags},ungrounded-candidate")
                obs_res = self.observe(
                    facet_key=stage_key,
                    category=cat,
                    title=clean_title,
                    content=clean_content,
                    scope=clean_scope,
                    conversation_id=conversation_id,
                    sample=clean_content,
                    tags=stage_tags,
                    promote_threshold=2,
                    importance=min(clean_imp, 3),
                )
                return {
                    "staged": True,
                    "reason": "insufficient_evidence",
                    "detail": ev_check["reason"],
                    "observation": obs_res.get("observation"),
                }, "staged"

        with self._connect(immediate=True) as conn:
            result, action = self._save_in_conn(
                conn,
                category=cat,
                title=clean_title,
                content=clean_content,
                scope=scope,
                key=key,
                memory_id=memory_id,
                tags=tags,
                importance=importance,
                evidence=evidence,
                respect_tombstones=respect_tombstones,
                on_similar=on_similar,
                similarity_threshold=similarity_threshold,
                protected=protected,
                source_doc=source_doc,
                revision=revision,
                idempotency_key=idempotency_key,
                allow_protected_update=allow_protected_update,
            )

        if action in ("created", "updated", "merged"):
            self._refresh_mirror_safe()
        return result, action

    def promote(self, *, memory_id: int, importance: int = 4) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
            if row is None:
                return None
            tags = [t for t in (row["tags"] or "").split(",") if t and t != "auto-captured"]
            new_tags = ",".join(tags)
            new_imp = max(int(row["importance"]), max(1, min(5, int(importance))))
            now = utc_now_iso()
            conn.execute(
                "UPDATE memories SET tags = ?, importance = ?, updated_at = ?, archived_at = NULL WHERE id = ?",
                (new_tags, new_imp, now, row["id"]),
            )
            self._sync_fts(conn, row["id"], row["key"], row["title"], row["content"], new_tags, row["category"], row["evidence"] or "")
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
            res = self._row_to_dict(updated)
        self._refresh_mirror_safe()
        return res

    def archive(
        self,
        *,
        memory_id: Optional[int] = None,
        key: Optional[str] = None,
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if memory_id is None and not (key and key.strip()):
            raise ValueError("Provide either id or key to archive a memory")
        with self._connect(immediate=True) as conn:
            if memory_id is not None:
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
            else:
                row = conn.execute("SELECT * FROM memories WHERE key = ?", (key.strip().lower(),)).fetchone()
            if row is None:
                return None
            if int(row["importance"]) >= 5 and not force:
                raise ValueError("Refused to archive ★5 core redline memory (exempt from archiving).")
            if ("protected" in row.keys() and bool(row["protected"])) and not force:
                raise ValueError("Refused to archive protected memory without force=True.")
            now = utc_now_iso()
            conn.execute(
                "UPDATE memories SET archived_at = COALESCE(archived_at, ?), updated_at = ? WHERE id = ?",
                (now, now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
            res = self._row_to_dict(updated)
        self._refresh_mirror_safe()
        return res

    def unarchive(
        self,
        *,
        memory_id: Optional[int] = None,
        key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if memory_id is None and not (key and key.strip()):
            raise ValueError("Provide either id or key to restore a memory")
        with self._connect(immediate=True) as conn:
            if memory_id is not None:
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
            else:
                row = conn.execute("SELECT * FROM memories WHERE key = ?", (key.strip().lower(),)).fetchone()
            if row is None:
                return None
            now = utc_now_iso()
            conn.execute("UPDATE memories SET archived_at = NULL, updated_at = ? WHERE id = ?", (now, row["id"]))
            self._sync_fts(conn, row["id"], row["key"], row["title"], row["content"], row["tags"] or "", row["category"], row["evidence"] or "")
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
            res = self._row_to_dict(updated)
        self._refresh_mirror_safe()
        return res

    def auto_archive_stale(
        self,
        *,
        auto_days: int = 30,
        low_importance_days: int = 60,
        mid_importance_days: Optional[int] = 90,
        dry_run: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ref_now = now_dt or datetime.now(timezone.utc)
        now_iso = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
        candidates: List[Dict[str, Any]] = []

        with self._connect(immediate=not dry_run) as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE archived_at IS NULL AND importance < 4 AND hit_count = 0 AND protected = 0 ORDER BY updated_at ASC"
            ).fetchall()
            for row in rows:
                imp = int(row["importance"])
                if imp >= 5:
                    continue
                tags = [t for t in (row["tags"] or "").split(",") if t]
                is_auto = "auto-captured" in tags
                age_days = _days_since(row["last_accessed_at"] or row["updated_at"] or row["created_at"], ref_now)

                reason = ""
                if is_auto and imp <= 3 and age_days >= max(1, int(auto_days)):
                    reason = f"auto-captured, 0 hits, {int(age_days)}d >= {auto_days}d"
                elif imp <= 2 and age_days >= max(1, int(low_importance_days)):
                    reason = f"low importance (★{imp}), 0 hits, {int(age_days)}d >= {low_importance_days}d"
                elif mid_importance_days is not None and imp == 3 and age_days >= max(1, int(mid_importance_days)):
                    reason = f"★3 untouched, 0 hits, {int(age_days)}d >= {mid_importance_days}d"

                if reason:
                    item = self._row_to_dict(row)
                    item["archive_reason"] = reason
                    candidates.append(item)

            if not dry_run and candidates:
                ids = [int(c["id"]) for c in candidates]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE memories SET archived_at = ? WHERE id IN ({placeholders}) AND importance < 5",
                    [now_iso, *ids],
                )
                for c in candidates:
                    c["archived_at"] = now_iso

        if not dry_run and candidates:
            self._refresh_mirror_safe()

        return {
            "dry_run": bool(dry_run),
            "archived_count": len(candidates),
            "archived_ids": [int(c["id"]) for c in candidates],
            "memories": candidates,
        }

    def purge_archived(
        self,
        *,
        memory_id: Optional[int] = None,
        older_than_days: Optional[int] = None,
        forget: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ref_now = now_dt or datetime.now(timezone.utc)
        purged: List[Dict[str, Any]] = []
        with self._connect(immediate=True) as conn:
            if memory_id is not None:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE id = ? AND archived_at IS NOT NULL",
                    (int(memory_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE archived_at IS NOT NULL ORDER BY archived_at ASC"
                ).fetchall()

            for row in rows:
                if older_than_days is not None:
                    arch_age = _days_since(row["archived_at"], ref_now)
                    if arch_age < float(older_than_days):
                        continue
                if forget:
                    now_iso = ref_now.strftime("%Y-%m-%dT%H:%M:%SZ")
                    conn.execute(
                        "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                        (content_hash(row["content"]), row["title"][:100], now_iso),
                    )
                    if len((row["title"] or "").strip()) >= 8:
                        conn.execute(
                            "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                            (content_hash(row["title"]), row["title"][:100], now_iso),
                        )
                conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
                conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row["id"],))
                purged.append(self._row_to_dict(row))

        if purged:
            self._refresh_mirror_safe()
        return {"purged_count": len(purged), "purged_ids": [p["id"] for p in purged], "forgotten": bool(forget)}

    def get_many(
        self,
        *,
        ids: Optional[Sequence[int]] = None,
        keys: Optional[Sequence[str]] = None,
        record_hits: bool = True,
    ) -> List[Dict[str, Any]]:
        clean_ids = [int(i) for i in (ids or [])]
        clean_keys = [k.strip().lower() for k in (keys or []) if isinstance(k, str) and k.strip()]
        if not clean_ids and not clean_keys:
            return []

        clauses: List[str] = []
        params: List[Any] = []
        if clean_ids:
            clauses.append(f"id IN ({','.join('?' for _ in clean_ids)})")
            params.extend(clean_ids)
        if clean_keys:
            clauses.append(f"key IN ({','.join('?' for _ in clean_keys)})")
            params.extend(clean_keys)

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' OR '.join(clauses)} ORDER BY importance DESC, updated_at DESC",
                params,
            ).fetchall()
            items = [self._row_to_dict(r) for r in rows]
            if record_hits and items:
                now = utc_now_iso()
                hit_ids = [it["id"] for it in items]
                conn.execute(
                    f"UPDATE memories SET hit_count = hit_count + 1, last_accessed_at = ? WHERE id IN ({','.join('?' for _ in hit_ids)})",
                    [now, *hit_ids],
                )
            return items

    def delete(
        self,
        *,
        memory_id: Optional[int] = None,
        key: Optional[str] = None,
        forget: bool = False,
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if memory_id is None and not (key and key.strip()):
            raise ValueError("Provide either id or key to delete a memory")
        with self._connect(immediate=True) as conn:
            if memory_id is not None:
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
            else:
                row = conn.execute("SELECT * FROM memories WHERE key = ?", (key.strip().lower(),)).fetchone()
            if row is None:
                return None
            if ("protected" in row.keys() and bool(row["protected"])) and not force:
                raise ValueError("Refused to delete protected memory without force=True.")

            if forget:
                now = utc_now_iso()
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                    (content_hash(row["content"]), row["title"][:100], now),
                )
                if len((row["title"] or "").strip()) >= 8:
                    conn.execute(
                        "INSERT OR REPLACE INTO tombstones(hash, preview, created_at) VALUES (?, ?, ?)",
                        (content_hash(row["title"]), row["title"][:100], now),
                    )

            conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row["id"],))
            deleted = self._row_to_dict(row)
            deleted["forgotten"] = bool(forget)

        self._refresh_mirror_safe()
        return deleted

    def query_by_source(
        self,
        *,
        source_doc: str,
        revision: Optional[str] = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Bidirectional provenance lookup: find all memories derived from `source_doc`."""
        clean_source = (source_doc or "").strip()
        if not clean_source:
            return []
        clauses = ["source_doc = ?"]
        params: List[Any] = [clean_source]
        if revision is not None and str(revision).strip():
            clauses.append("revision = ?")
            params.append(str(revision).strip())
        if not include_archived:
            clauses.append("archived_at IS NULL")
        params.append(max(1, min(500, int(limit))))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(clauses)} ORDER BY importance DESC, updated_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def list_memories(
        self,
        *,
        category: Optional[str] = None,
        scopes: Optional[Sequence[str]] = None,
        include_global: bool = True,
        min_importance: int = 1,
        only_auto: bool = False,
        include_archived: bool = False,
        only_archived: bool = False,
        limit: Optional[int] = 30,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = ["m.importance >= ?"]
        params: List[Any] = [max(1, min(5, int(min_importance)))]

        if only_archived:
            clauses.append("m.archived_at IS NOT NULL")
        elif not include_archived:
            clauses.append("m.archived_at IS NULL")

        if category:
            cat = category.strip().lower()
            if cat not in VALID_CATEGORIES:
                raise ValueError(f"Invalid category '{category}'")
            clauses.append("m.category = ?")
            params.append(cat)

        if only_auto:
            clauses.append("(',' || m.tags || ',') LIKE '%,auto-captured,%'")

        scope_sql, scope_params = build_scope_filter_clause(scopes, include_global=include_global)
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

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT m.* FROM memories m WHERE {where} ORDER BY {order_sql} {limit_sql}",
                params,
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def search(
        self,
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
        with self._connect() as conn:
            return search_in_conn(
                conn,
                query,
                category=category,
                scopes=scopes,
                include_global=include_global,
                limit=limit,
                drop_stopwords=drop_stopwords,
                exclude_ids=exclude_ids,
                include_archived=include_archived,
                record_hits=record_hits,
                reranker=reranker or self.reranker,
            )

    def get_startup_bundle(
        self,
        *,
        scopes: Optional[Sequence[str]] = None,
        max_pinned: int = 8,
        max_index: int = 20,
        max_chars: int = 2200,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        candidates = self.list_memories(scopes=scopes, include_global=True, min_importance=3, limit=200)
        now_dt = datetime.now(timezone.utc)
        cat_order = {"preference": 0, "pitfall": 1, "decision": 2, "context": 3}

        def sort_key(m: Dict[str, Any]) -> Tuple[Any, ...]:
            age = _days_since(m["last_accessed_at"] or m["updated_at"], now_dt)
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

    def stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NULL").fetchone()[0]
            archived_count = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL").fetchone()[0]
            auto_count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE archived_at IS NULL AND (',' || tags || ',') LIKE '%,auto-captured,%'"
            ).fetchone()[0]
            observing_count = conn.execute(
                "SELECT COUNT(*) FROM observations WHERE status = 'observing'"
            ).fetchone()[0]
            tombstones = conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0]
            by_cat = {
                r["category"]: r["cnt"]
                for r in conn.execute(
                    "SELECT category, COUNT(*) AS cnt FROM memories WHERE archived_at IS NULL GROUP BY category"
                ).fetchall()
            }
            by_scope = {
                r["scope"]: r["cnt"]
                for r in conn.execute(
                    "SELECT scope, COUNT(*) AS cnt FROM memories WHERE archived_at IS NULL GROUP BY scope"
                ).fetchall()
            }
            return {
                "total": total,
                "archived_count": archived_count,
                "total_including_archived": total + archived_count,
                "auto_captured": auto_count,
                "observing_count": observing_count,
                "tombstone_count": tombstones,
                "by_category": by_cat,
                "by_scope": by_scope,
                "db_path": str(self.db_path),
                "mirror_path": str(self.mirror_path),
            }

    def runtime_report(self, *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        """Export strictly anonymized daily runtime statistics (zero titles, contents, keys, or paths)."""
        ref_now = now_dt or datetime.now(timezone.utc)
        with self._connect() as conn:
            active_rows = conn.execute(
                "SELECT id, category, scope, title, content, evidence, tags, importance, hit_count, created_at, updated_at, last_accessed_at "
                "FROM memories WHERE archived_at IS NULL"
            ).fetchall()
            archived_count = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL").fetchone()[0]
            obs_counts = {
                r["status"]: int(r["cnt"])
                for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM observations GROUP BY status").fetchall()
            }
            tombstones = int(conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0])
            earliest_row = conn.execute("SELECT MIN(created_at) AS earliest FROM memories").fetchone()
            earliest_ts = earliest_row["earliest"] if earliest_row else None

        by_cat: Dict[str, int] = {}
        by_imp: Dict[str, int] = {}
        hit_buckets = {"zero": 0, "1_to_3": 0, "4_to_10": 0, "over_10": 0}
        unique_project_scopes = set()
        global_count = 0
        auto_captured = 0
        auto_promoted = 0
        curated = 0
        evidence_eligible = 0
        evidence_present = 0
        total_hits = 0

        for r in active_rows:
            cat = str(r["category"])
            by_cat[cat] = by_cat.get(cat, 0) + 1
            imp_key = f"star_{int(r['importance'])}"
            by_imp[imp_key] = by_imp.get(imp_key, 0) + 1

            if r["scope"] == "global":
                global_count += 1
            else:
                unique_project_scopes.add(r["scope"])

            tags = [t for t in (r["tags"] or "").split(",") if t]
            if "auto-captured" in tags:
                auto_captured += 1
            elif "auto-promoted" in tags:
                auto_promoted += 1
            else:
                curated += 1

            if cat in ("pitfall", "decision"):
                evidence_eligible += 1
                if (r["evidence"] or "").strip():
                    evidence_present += 1

            hc = int(r["hit_count"] or 0)
            total_hits += hc
            if hc == 0:
                hit_buckets["zero"] += 1
            elif hc <= 3:
                hit_buckets["1_to_3"] += 1
            elif hc <= 10:
                hit_buckets["4_to_10"] += 1
            else:
                hit_buckets["over_10"] += 1

        pinned, indexed = self.get_startup_bundle(scopes=None)
        startup_text = format_startup_bundle(pinned, indexed, reason="SessionStart")
        startup_chars = len(startup_text)
        startup_est_tokens = int(round(startup_chars / 1.8)) if startup_chars else 0

        active_total = len(active_rows)
        days_active = round(_days_since(earliest_ts, ref_now), 1) if earliest_ts else 0.0
        reused_count = active_total - hit_buckets["zero"]

        return {
            "anonymized": True,
            "generated_at_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "days_since_first_memory": days_active,
            "memories": {
                "active_total": active_total,
                "archived_total": int(archived_count),
                "by_category": by_cat,
                "by_importance": by_imp,
                "global_count": global_count,
                "project_scoped_count": active_total - global_count,
                "distinct_project_scopes": len(unique_project_scopes),
            },
            "provenance": {
                "curated": curated,
                "auto_promoted": auto_promoted,
                "auto_captured": auto_captured,
                "pitfall_decision_evidence_coverage_pct": (
                    round(evidence_present / evidence_eligible * 100, 1) if evidence_eligible else 100.0
                ),
            },
            "governance": {
                "observations_observing": obs_counts.get("observing", 0),
                "observations_promoted": obs_counts.get("promoted", 0),
                "observations_dismissed": obs_counts.get("dismissed", 0),
                "tombstone_count": tombstones,
            },
            "retrieval_reuse": {
                "total_hits": total_hits,
                "reused_memories": reused_count,
                "reuse_rate_pct": round(reused_count / active_total * 100, 1) if active_total else 0.0,
                "hit_buckets": hit_buckets,
            },
            "startup_injection_cost": {
                "pinned_full_count": len(pinned),
                "indexed_compact_count": len(indexed),
                "chars": startup_chars,
                "est_tokens": startup_est_tokens,
            },
        }

    def _validate_export_path(
        self,
        output_path: Path,
        scopes: Optional[Sequence[str]] = None,
    ) -> Path:
        target = Path(output_path).expanduser().resolve()
        allowed_roots: List[Path] = [self.db_path.parent.resolve()]
        home = resolve_effective_home()

        for raw_scope in scopes or []:
            if not raw_scope or str(raw_scope).strip().lower() == "global":
                continue
            cand = Path(normalize_scope(str(raw_scope))).resolve()
            if cand == Path("/") or (home is not None and cand == home):
                continue
            if cand.is_dir() and cand not in allowed_roots:
                allowed_roots.append(cand)

        for root in allowed_roots:
            try:
                if os.path.commonpath([str(root), str(target)]) == str(root):
                    return target
            except ValueError:
                continue

        raise ValueError(
            f"Refused to export outside allowed directories ({', '.join(str(r) for r in allowed_roots)}): {target}"
        )

    def export_markdown(
        self,
        *,
        scopes: Optional[Sequence[str]] = None,
        include_global: bool = True,
        output_path: Optional[Path] = None,
        enforce_path_whitelist: bool = True,
    ) -> Tuple[str, Optional[Path]]:
        validated_target: Optional[Path] = None
        if output_path is not None:
            if enforce_path_whitelist:
                validated_target = self._validate_export_path(output_path, scopes=scopes)
            else:
                validated_target = Path(output_path).expanduser().resolve()

        items = self.list_memories(scopes=scopes, include_global=include_global, min_importance=1, limit=None)
        with self._connect() as conn:
            archived_total = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL").fetchone()[0]

        lines: List[str] = [
            "# Memory Vault",
            "",
            f"- Updated at (UTC): `{utc_now_iso()}`",
            f"- Database: `{self.db_path}`",
            f"- Total memories: {len(items)}" + (f" (archived: {archived_total})" if archived_total else ""),
            "",
        ]
        grouped: Dict[str, List[Dict[str, Any]]] = {c: [] for c in VALID_CATEGORIES}
        for it in items:
            grouped.setdefault(it["category"], []).append(it)

        labels = {
            "preference": "偏好 (Preferences)",
            "pitfall": "踩坑记录 (Pitfalls)",
            "decision": "架构与决策 (Decisions)",
            "context": "长期背景 (Context)",
        }
        for cat in VALID_CATEGORIES:
            group = grouped.get(cat, [])
            if not group:
                continue
            lines.append(f"## {labels[cat]}")
            lines.append("")
            for m in group:
                scope_tag = "global" if m["scope"] == "global" else Path(m["scope"]).name
                key_part = f" · key=`{m['key']}`" if m["key"] else ""
                tags_part = f" · tags=`{', '.join(m['tags'])}`" if m["tags"] else ""
                hits_part = f" · hits={m['hit_count']}" if m["hit_count"] else ""
                lines.append(
                    f"### #{m['id']} {m['title']} (★{m['importance']} · {scope_tag}{key_part}{tags_part}{hits_part})"
                )
                lines.append("")
                lines.append(m["content"])
                if m.get("evidence"):
                    lines.append("")
                    lines.append(f"> Evidence: `{m['evidence']}`")
                lines.append("")

        md = "\n".join(lines).strip() + "\n"
        saved_path: Optional[Path] = None
        if validated_target is not None:
            self._write_file_atomic(validated_target, md)
            saved_path = validated_target
        return md, saved_path


__all__ = [
    "BigramDecayReranker",
    "MemoryStore",
    "Reranker",
    "VALID_CATEGORIES",
    "contains_secret",
    "content_hash",
    "extract_query_terms",
    "format_memories_for_injection",
    "format_startup_bundle",
    "get_db_path",
    "neutralize_for_injection",
    "normalize_scope",
    "normalize_tags",
    "resolve_git_root",
    "tokenize_for_index",
    "utc_now_iso",
]
