"""Thin facade class `MemoryStore` orchestrating db, tokenizer, search, observations, archive, and mirror."""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from memory_vault.archive import (
    archive_in_conn,
    auto_archive_stale_in_conn,
    build_runtime_report,
    consolidate_in_conn,
    purge_archived_in_conn,
    stats_in_conn,
    unarchive_in_conn,
)
from memory_vault.db import (
    delete_in_conn,
    get_evolution_chain_in_conn,
    init_schema,
    open_connection,
    promote_in_conn,
    query_by_source_in_conn,
    record_hits_in_conn,
    row_to_dict,
    save_in_conn,
    sync_fts,
)
from memory_vault.facets import assess_evidence
from memory_vault.logger import log_event
from memory_vault.mirror import (
    export_markdown as mirror_export_markdown, mirror_content_sha256,
    refresh_mirror_guarded, sync_from_markdown_in_store,
    validate_export_path, write_file_atomic,
)
from memory_vault.observations import (
    add_tombstone_in_conn, dismiss_observation_in_conn, is_tombstoned_in_conn,
    list_observations_in_conn, list_tombstones_in_conn, obs_row_to_dict,
    observe_in_conn, promote_observation_in_conn, remove_tombstone_in_conn,
)
from memory_vault.search import (
    DEFAULT_RERANKER, BigramDecayReranker, Reranker, Retriever,
    find_similar_in_conn, hybrid_search_in_conn, list_memories_in_conn,
    search_in_conn, select_startup_bundle,
)
from memory_vault.tokenizer import (  # noqa: F401 - re-exported for backward compatibility
    CJK_RE, GENERIC_CONTEXT_TERMS, INJECT_TAG_RE, SECRET_PATTERNS, STOPWORDS,
    SUBTOKEN_SPLIT_RE, TOKEN_SPLIT_RE, VALID_CATEGORIES, _days_since, _home_dir,
    contains_secret, content_hash, extract_query_terms, format_memories_for_injection,
    format_startup_bundle, get_db_path, neutralize_for_injection, normalize_scope,
    normalize_tags, quote_fts_term as _quote_fts_term, resolve_effective_home,
    resolve_git_root, tokenize_for_index, utc_now_iso,
)


class MemoryStore:
    def __init__(
        self,
        db_path: Optional[Path] = None,
        auto_mirror: bool = True,
        reranker: Optional[Reranker] = None,
        retriever: Optional[Retriever] = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve() if db_path else get_db_path()
        self.mirror_path = self.db_path.parent / "MEMORIES.md"
        self.auto_mirror = auto_mirror
        self.reranker: Reranker = reranker or DEFAULT_RERANKER
        self.retriever: Optional[Retriever] = retriever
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

    @staticmethod
    def _obs_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return obs_row_to_dict(row)

    @staticmethod
    def _is_tombstoned_in_conn(conn: sqlite3.Connection, *texts: Optional[str]) -> bool:
        return is_tombstoned_in_conn(conn, *texts)

    def _write_file_atomic(self, target_path: Path, text: str) -> None:
        write_file_atomic(target_path, text)

    def _validate_export_path(
        self,
        output_path: Path,
        scopes: Optional[Sequence[str]] = None,
    ) -> Path:
        return validate_export_path(output_path, db_path=self.db_path, scopes=scopes)

    def _refresh_mirror_safe(self, *, force: bool = False) -> Dict[str, Any]:
        if not self.auto_mirror:
            return {"status": "disabled"}
        try:
            return refresh_mirror_guarded(
                db_path=self.db_path,
                mirror_path=self.mirror_path,
                render_fn=lambda: self.export_markdown(output_path=None)[0],
                get_meta_fn=self.get_meta,
                set_meta_fn=self.set_meta,
                force=force,
            )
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
            return {"status": "error", "error": str(exc)}

    def _record_hits(self, ids: Sequence[int], *, hit_kind: str = "use") -> None:
        if not ids:
            return
        with self._connect(immediate=True) as conn:
            record_hits_in_conn(conn, [int(i) for i in ids], hit_kind=hit_kind)

    def _sync_retriever_upsert(self, conn: sqlite3.Connection, mem: Optional[Dict[str, Any]]) -> None:
        if self.retriever is None or mem is None or "id" not in mem:
            return
        hook = getattr(self.retriever, "on_upsert", None)
        if callable(hook):
            hook(conn, mem)

    def _sync_retriever_delete(self, conn: sqlite3.Connection, memory_ids: Sequence[int]) -> None:
        if self.retriever is None:
            return
        hook = getattr(self.retriever, "on_delete", None)
        if callable(hook):
            for mid in memory_ids:
                hook(conn, int(mid))

    # --- Vault metadata ---

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM vault_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect(immediate=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO vault_meta(key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    # --- Tombstones & observation pool ---

    def is_tombstoned(self, *texts: Optional[str]) -> bool:
        with self._connect() as conn:
            return is_tombstoned_in_conn(conn, *texts)

    def add_tombstone(self, text: str, preview: str = "") -> Optional[str]:
        with self._connect(immediate=True) as conn:
            return add_tombstone_in_conn(conn, text, preview)

    def list_tombstones(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return list_tombstones_in_conn(conn, limit=limit)

    def remove_tombstone(self, hash_str: str) -> bool:
        with self._connect(immediate=True) as conn:
            return remove_tombstone_in_conn(conn, hash_str)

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
        with self._connect(immediate=True) as conn:
            response, promoted_mem = observe_in_conn(
                conn,
                save_fn=self._save_in_conn,
                facet_key=facet_key,
                category=category,
                title=title,
                content=content,
                scope=scope,
                conversation_id=conversation_id,
                sample=sample,
                tags=tags,
                promote_threshold=promote_threshold,
                importance=importance,
            )
            if promoted_mem is not None:
                self._sync_retriever_upsert(conn, promoted_mem)
        if promoted_mem is not None:
            self._refresh_mirror_safe()
        return response

    def list_observations(self, *, status: Optional[str] = "observing", limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return list_observations_in_conn(conn, status=status, limit=limit)

    def promote_observation(self, *, obs_id: int, importance: int = 4) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            result = promote_observation_in_conn(
                conn,
                obs_id=obs_id,
                importance=importance,
                save_fn=self._save_in_conn,
            )
        if result is not None:
            self._refresh_mirror_safe()
        return result

    def dismiss_observation(self, *, obs_id: int, forget: bool = True) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            return dismiss_observation_in_conn(conn, obs_id=obs_id, forget=forget)

    # --- Memory CRUD & similarity merge ---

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

    def _save_in_conn(self, conn: sqlite3.Connection, **kwargs: Any) -> Tuple[Dict[str, Any], str]:
        return save_in_conn(
            conn,
            is_tombstoned_fn=is_tombstoned_in_conn,
            find_similar_fn=lambda c, **kw: find_similar_in_conn(c, reranker=self.reranker, **kw),
            **kwargs,
        )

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
        supersedes_id: Optional[int] = None,
        supersedes_key: Optional[str] = None,
        valid_until: Optional[str] = None,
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
                category=cat, title=clean_title, content=clean_content, scope=scope, key=key,
                memory_id=memory_id, tags=tags, importance=importance, evidence=evidence,
                respect_tombstones=respect_tombstones, on_similar=on_similar,
                similarity_threshold=similarity_threshold, protected=protected,
                source_doc=source_doc, revision=revision, idempotency_key=idempotency_key,
                allow_protected_update=allow_protected_update,
                supersedes_id=supersedes_id, supersedes_key=supersedes_key, valid_until=valid_until,
            )
            if action in ("created", "updated", "merged"):
                self._sync_retriever_upsert(conn, result)

        if action in ("created", "updated", "merged"):
            self._refresh_mirror_safe()
        return result, action

    def promote(self, *, memory_id: int, importance: int = 4) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            res = promote_in_conn(conn, memory_id=memory_id, importance=importance)
            self._sync_retriever_upsert(conn, res)
        if res is not None:
            self._refresh_mirror_safe()
        return res

    def delete(
        self,
        *,
        memory_id: Optional[int] = None,
        key: Optional[str] = None,
        forget: bool = False,
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            deleted = delete_in_conn(
                conn, add_tombstone_fn=add_tombstone_in_conn,
                memory_id=memory_id, key=key, forget=forget, force=force,
            )
            if deleted is not None:
                self._sync_retriever_delete(conn, [deleted["id"]])
        if deleted is not None:
            self._refresh_mirror_safe()
        return deleted

    def get_evolution_chain(self, *, memory_id: Optional[int] = None, key: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return get_evolution_chain_in_conn(conn, memory_id=memory_id, key=key)

    def query_by_source(
        self,
        *,
        source_doc: str,
        revision: Optional[str] = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return query_by_source_in_conn(
                conn, source_doc=source_doc, revision=revision,
                include_archived=include_archived, limit=limit,
            )

    # --- Cold archiving ---

    def archive(self, *, memory_id: Optional[int] = None, key: Optional[str] = None, force: bool = False) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            res = archive_in_conn(conn, memory_id=memory_id, key=key, force=force)
        if res is not None:
            self._refresh_mirror_safe()
        return res

    def unarchive(self, *, memory_id: Optional[int] = None, key: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._connect(immediate=True) as conn:
            res = unarchive_in_conn(conn, memory_id=memory_id, key=key)
            self._sync_retriever_upsert(conn, res)
        if res is not None:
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
        with self._connect(immediate=not dry_run) as conn:
            res = auto_archive_stale_in_conn(
                conn,
                auto_days=auto_days,
                low_importance_days=low_importance_days,
                mid_importance_days=mid_importance_days,
                dry_run=dry_run,
                now_dt=now_dt,
            )
        if not dry_run and res["archived_count"] > 0:
            self._refresh_mirror_safe()
        return res

    def purge_archived(
        self,
        *,
        memory_id: Optional[int] = None,
        older_than_days: Optional[int] = None,
        forget: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        with self._connect(immediate=True) as conn:
            res = purge_archived_in_conn(
                conn, memory_id=memory_id, older_than_days=older_than_days, forget=forget, now_dt=now_dt,
            )
            if res["purged_ids"]:
                self._sync_retriever_delete(conn, res["purged_ids"])
        if res["purged_count"] > 0:
            self._refresh_mirror_safe()
        return res

    # --- Retrieval & progressive disclosure ---

    def get_many(
        self,
        *,
        ids: Optional[Sequence[int]] = None,
        keys: Optional[Sequence[str]] = None,
        record_hits: bool = True,
        hit_kind: str = "use",
        include_archived: bool = True,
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

        where = f"({' OR '.join(clauses)})"
        if not include_archived:
            where = f"{where} AND archived_at IS NULL"

        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY importance DESC, updated_at DESC",
                params,
            ).fetchall()
            items = [self._row_to_dict(r) for r in rows]

        if record_hits and items:
            self._record_hits([it["id"] for it in items], hit_kind=hit_kind)
        return items

    def list_memories(
        self,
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
        with self._connect() as conn:
            return list_memories_in_conn(
                conn, category=category, scopes=scopes, include_global=include_global,
                include_child_scopes=include_child_scopes, min_importance=min_importance,
                only_auto=only_auto, include_archived=include_archived,
                only_archived=only_archived, include_superseded=include_superseded, limit=limit,
            )

    def search(
        self,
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
        hit_kind: str = "use",
        reranker: Optional[Reranker] = None,
        retriever: Optional[Retriever] = None,
    ) -> List[Dict[str, Any]]:
        active_retriever = retriever if retriever is not None else self.retriever
        with self._connect() as conn:
            if active_retriever is not None:
                results = hybrid_search_in_conn(
                    conn, query, retriever=active_retriever, category=category, scopes=scopes,
                    include_global=include_global, include_child_scopes=include_child_scopes,
                    limit=limit, drop_stopwords=drop_stopwords, exclude_ids=exclude_ids,
                    include_archived=include_archived, include_superseded=include_superseded,
                    reranker=reranker or self.reranker,
                )
            else:
                results = search_in_conn(
                    conn, query, category=category, scopes=scopes, include_global=include_global,
                    include_child_scopes=include_child_scopes, limit=limit,
                    drop_stopwords=drop_stopwords, exclude_ids=exclude_ids,
                    include_archived=include_archived, include_superseded=include_superseded,
                    record_hits=False, reranker=reranker or self.reranker,
                )
        if record_hits and results:
            self._record_hits([r["id"] for r in results], hit_kind=hit_kind)
        return results

    def get_startup_bundle(
        self,
        *,
        scopes: Optional[Sequence[str]] = None,
        include_child_scopes: bool = False,
        max_pinned: int = 8,
        max_index: int = 20,
        max_chars: int = 2200,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        candidates = self.list_memories(
            scopes=scopes,
            include_global=True,
            include_child_scopes=include_child_scopes,
            min_importance=3,
            limit=200,
        )
        return select_startup_bundle(
            candidates,
            max_pinned=max_pinned,
            max_index=max_index,
            max_chars=max_chars,
        )

    # --- Stats & Markdown export ---

    def stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            return stats_in_conn(conn, db_path=self.db_path, mirror_path=self.mirror_path)

    def runtime_report(self, *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        with self._connect() as conn:
            return build_runtime_report(
                conn,
                startup_bundle_fn=lambda: self.get_startup_bundle(scopes=None),
                now_dt=now_dt,
            )

    def export_markdown(
        self,
        *,
        scopes: Optional[Sequence[str]] = None,
        include_global: bool = True,
        output_path: Optional[Path] = None,
        enforce_path_whitelist: bool = True,
        force_mirror: bool = False,
    ) -> Tuple[str, Optional[Path]]:
        items = self.list_memories(scopes=scopes, include_global=include_global, min_importance=1, limit=None)
        with self._connect() as conn:
            archived_total = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL").fetchone()[0]
        if output_path is not None and not scopes and Path(output_path).expanduser().resolve() == self.mirror_path.resolve():
            res = refresh_mirror_guarded(
                db_path=self.db_path, mirror_path=self.mirror_path,
                render_fn=lambda: mirror_export_markdown(items, db_path=self.db_path, archived_total=int(archived_total), output_path=None)[0],
                get_meta_fn=self.get_meta, set_meta_fn=self.set_meta, force=force_mirror,
            )
            if res.get("status") == "updated" and self.mirror_path.is_file():
                return self.mirror_path.read_text(encoding="utf-8"), self.mirror_path.resolve()
            md = mirror_export_markdown(items, db_path=self.db_path, archived_total=int(archived_total), output_path=None)[0]
            return md, None
        md, saved = mirror_export_markdown(
            items, db_path=self.db_path, archived_total=int(archived_total),
            output_path=output_path, scopes=scopes, enforce_path_whitelist=enforce_path_whitelist,
        )
        if saved is not None and not scopes and saved == self.mirror_path.resolve():
            self.set_meta("last_mirror_sha256", mirror_content_sha256(md))
            self.set_meta("mirror_dirty", "0")
        return md, saved

    def sync_from_markdown(self, *, md_path: Optional[Path] = None, dry_run: bool = False, force: bool = False) -> Dict[str, Any]:
        return sync_from_markdown_in_store(self, md_path=md_path, dry_run=dry_run, force=force)

    def consolidate(
        self,
        *,
        dry_run: bool = True,
        similarity_threshold: float = 0.72,
        auto_days: int = 30,
        low_importance_days: int = 60,
        mid_importance_days: Optional[int] = 90,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        with self._connect(immediate=not dry_run) as conn:
            res = consolidate_in_conn(
                conn, similarity_threshold=similarity_threshold, auto_days=auto_days,
                low_importance_days=low_importance_days, mid_importance_days=mid_importance_days,
                dry_run=dry_run, now_dt=now_dt,
            )
        if not dry_run and (res["merged_count"] > 0 or res["stale_archive"]["archived_count"] > 0):
            self._refresh_mirror_safe()
        return res


__all__ = [
    "BigramDecayReranker", "MemoryStore", "Reranker", "Retriever", "VALID_CATEGORIES",
    "contains_secret", "content_hash", "extract_query_terms", "format_memories_for_injection",
    "format_startup_bundle", "get_db_path", "neutralize_for_injection", "normalize_scope",
    "normalize_tags", "resolve_git_root", "tokenize_for_index", "utc_now_iso",
]
