"""SQLite connection management, PRAGMA user_version incremental migrations, and multi-column FTS5 sync."""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from memory_vault.logger import log_event
from memory_vault.tokenizer import (
    content_hash,
    normalize_scope,
    normalize_tags,
    resolve_effective_home,
    tokenize_for_index,
    utc_now_iso,
)

SCHEMA_VERSION = 6


def sync_fts(
    conn: sqlite3.Connection,
    row_id: int,
    key: Optional[str],
    title: str,
    content: str,
    tags: str,
    category: str,
    evidence: str = "",
) -> None:
    """Update the multi-column FTS5 index (`header_tokens`, `body_tokens`) for one memory."""
    conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row_id,))
    header_tokens = tokenize_for_index(title, tags, key)
    body_tokens = tokenize_for_index(category, content, evidence)
    conn.execute(
        "INSERT INTO memories_fts(memory_id, header_tokens, body_tokens) VALUES (?, ?, ?)",
        (row_id, header_tokens, body_tokens),
    )


def rebuild_fts(conn: sqlite3.Connection) -> int:
    """Recreate multi-column `memories_fts` from all rows in `memories`."""
    conn.execute("DROP TABLE IF EXISTS memories_fts")
    conn.execute(
        """
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            memory_id UNINDEXED,
            header_tokens,
            body_tokens,
            tokenize = 'unicode61'
        )
        """
    )
    rows = conn.execute(
        "SELECT id, key, title, content, tags, category, evidence FROM memories"
    ).fetchall()
    for r in rows:
        sync_fts(
            conn,
            int(r["id"]),
            r["key"],
            r["title"],
            r["content"],
            r["tags"] or "",
            r["category"],
            r["evidence"] or "",
        )
    return len(rows)


def row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "key": row["key"],
        "category": row["category"],
        "scope": row["scope"],
        "title": row["title"],
        "content": row["content"],
        "evidence": (row["evidence"] or "") if "evidence" in keys else "",
        "tags": [t for t in (row["tags"] or "").split(",") if t],
        "importance": row["importance"],
        "hit_count": row["hit_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_accessed_at": row["last_accessed_at"],
        "archived_at": row["archived_at"] if "archived_at" in keys else None,
        "protected": bool(row["protected"]) if "protected" in keys else False,
        "source_doc": (row["source_doc"] or "") if "source_doc" in keys else "",
        "revision": (row["revision"] or "") if "revision" in keys else "",
        "idempotency_key": (row["idempotency_key"] or "") if "idempotency_key" in keys else "",
        "supersedes_id": row["supersedes_id"] if "supersedes_id" in keys else None,
        "superseded_by": row["superseded_by"] if "superseded_by" in keys else None,
        "valid_until": row["valid_until"] if "valid_until" in keys else None,
        "inject_count": int(row["inject_count"] or 0) if "inject_count" in keys else 0,
        "use_count": int(row["use_count"] or 0) if "use_count" in keys else 0,
    }


@contextmanager
def open_connection(db_path: Path, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with foreign keys & busy timeout, commit/rollback cleanly, and close it.

    `PRAGMA journal_mode=WAL` is configured once in `init_schema()` rather than per connection.
    When `immediate=True`, acquires SQLite's RESERVED write lock up-front via `BEGIN IMMEDIATE`
    to eliminate read-then-write TOCTOU races and lock-upgrade deadlocks under multi-process load.
    """
    if immediate:
        conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            else:
                conn.execute("COMMIT;")
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()


def _create_base_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE,
            category TEXT NOT NULL CHECK(category IN ('preference', 'pitfall', 'decision', 'context')),
            scope TEXT NOT NULL DEFAULT 'global',
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            evidence TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '',
            importance INTEGER NOT NULL DEFAULT 3 CHECK(importance BETWEEN 1 AND 5),
            hit_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_accessed_at TEXT,
            archived_at TEXT,
            protected INTEGER NOT NULL DEFAULT 0,
            source_doc TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            idempotency_key TEXT,
            supersedes_id INTEGER,
            superseded_by INTEGER,
            valid_until TEXT,
            inject_count INTEGER NOT NULL DEFAULT 0,
            use_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_memories_scope_cat_imp
            ON memories(scope, category, importance DESC, updated_at DESC)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_memories_updated
            ON memories(updated_at DESC)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tombstones (
            hash TEXT PRIMARY KEY,
            preview TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vault_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            facet_key TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('preference', 'pitfall', 'decision', 'context')),
            scope TEXT NOT NULL DEFAULT 'global',
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            tags TEXT NOT NULL DEFAULT '',
            evidence_count INTEGER NOT NULL DEFAULT 1,
            conversation_ids TEXT NOT NULL DEFAULT '[]',
            samples TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'observing' CHECK(status IN ('observing', 'promoted', 'dismissed')),
            promoted_memory_id INTEGER,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_observations_status_seen
            ON observations(status, evidence_count DESC, last_seen_at DESC)
        """
    )


def _is_schema_ready_readonly(db_path: Path) -> bool:
    """Return True when the database already matches SCHEMA_VERSION with no pending hygiene work.

    Runs strictly read-only without PRAGMA journal_mode=WAL, BEGIN IMMEDIATE, or UPDATE statements,
    so read-only hooks (SessionStart / PreInvocation) never contend for an exclusive write lock.
    """
    if not db_path.is_file():
        return False
    try:
        if db_path.stat().st_size <= 0:
            return False
    except OSError:
        return False

    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        conn.execute("PRAGMA busy_timeout=15000;")
        user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if user_version < SCHEMA_VERSION:
            return False
        mem_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        required_cols = {
            "evidence",
            "archived_at",
            "protected",
            "source_doc",
            "revision",
            "idempotency_key",
            "supersedes_id",
            "superseded_by",
            "valid_until",
            "inject_count",
            "use_count",
        }
        if not required_cols.issubset(mem_cols):
            return False
        fts_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories_fts)").fetchall()
        }
        if "header_tokens" not in fts_cols:
            return False
        has_mem = conn.execute("SELECT 1 FROM memories LIMIT 1").fetchone() is not None
        if has_mem:
            has_fts = conn.execute("SELECT 1 FROM memories_fts LIMIT 1").fetchone() is not None
            if not has_fts:
                return False
        home = resolve_effective_home()
        if home is not None:
            home_str = str(home)
            has_home_mem = (
                conn.execute("SELECT 1 FROM memories WHERE scope = ? LIMIT 1", (home_str,)).fetchone()
                is not None
            )
            if has_home_mem:
                return False
            has_home_obs = (
                conn.execute("SELECT 1 FROM observations WHERE scope = ? LIMIT 1", (home_str,)).fetchone()
                is not None
            )
            if has_home_obs:
                return False
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def init_schema(db_path: Path) -> None:
    """Initialize SQLite WAL mode and execute incremental `PRAGMA user_version` migrations."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if _is_schema_ready_readonly(db_path):
        return
    last_err: Optional[Exception] = None
    for attempt in range(8):
        conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")

            conn.execute("BEGIN IMMEDIATE;")
            try:
                user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
                _create_base_tables(conn)

                # v1 -> v3 column migrations (idempotent for pre-versioned legacy databases).
                existing_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
                }
                if "evidence" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN evidence TEXT NOT NULL DEFAULT ''")
                if "archived_at" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN archived_at TEXT")
                # v5 migrations: write-protection, bidirectional provenance, idempotency key
                if "protected" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN protected INTEGER NOT NULL DEFAULT 0")
                if "source_doc" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN source_doc TEXT NOT NULL DEFAULT ''")
                if "revision" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
                if "idempotency_key" not in existing_cols:
                    conn.execute("ALTER TABLE memories ADD COLUMN idempotency_key TEXT")
                # v6 migrations: bi-temporal fact evolution + passive-vs-active hit separation
                for col_name, col_ddl in (
                    ("supersedes_id", "INTEGER"),
                    ("superseded_by", "INTEGER"),
                    ("valid_until", "TEXT"),
                    ("inject_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("use_count", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_ddl}")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_archived "
                    "ON memories(archived_at, importance DESC, updated_at DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_source_doc "
                    "ON memories(source_doc, revision)"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_idempotency_key "
                    "ON memories(idempotency_key) "
                    "WHERE idempotency_key IS NOT NULL AND idempotency_key != ''"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_valid_until "
                    "ON memories(valid_until, archived_at, importance DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_supersedes "
                    "ON memories(supersedes_id)"
                )

                # v1.3.1 idempotent hygiene: migrate stray $HOME-scoped entries to 'global'.
                home = resolve_effective_home()
                if home is not None:
                    conn.execute("UPDATE memories SET scope = 'global' WHERE scope = ?", (str(home),))
                    conn.execute("UPDATE observations SET scope = 'global' WHERE scope = ?", (str(home),))

                # v4 migration: upgrade single-column FTS5 (`tokens`) to multi-column (`header_tokens`, `body_tokens`).
                fts_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(memories_fts)").fetchall()
                }
                needs_fts_upgrade = user_version < 4 or "header_tokens" not in fts_cols
                if needs_fts_upgrade:
                    rebuilt = rebuild_fts(conn)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                    if user_version > 0:
                        log_event(
                            "schema_migrated",
                            component="db",
                            db_path=db_path,
                            from_version=user_version,
                            to_version=SCHEMA_VERSION,
                            rebuilt_fts_rows=rebuilt,
                        )
                elif user_version < SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                    log_event(
                        "schema_migrated",
                        component="db",
                        db_path=db_path,
                        from_version=user_version,
                        to_version=SCHEMA_VERSION,
                        rebuilt_fts_rows=0,
                    )
                else:
                    # Resilience: auto-rebuild if memories exist while FTS table is empty.
                    mem_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                    fts_count = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
                    if mem_count > 0 and fts_count == 0:
                        rebuilt = rebuild_fts(conn)
                        log_event(
                            "fts_auto_rebuilt",
                            component="db",
                            db_path=db_path,
                            rebuilt_fts_rows=rebuilt,
                        )
                conn.execute("COMMIT;")
            except BaseException:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            return
        except sqlite3.OperationalError as exc:
            last_err = exc
            if "locked" not in str(exc).lower() or attempt == 7:
                log_event(
                    "schema_init_failed",
                    component="db",
                    level=logging.ERROR,
                    db_path=db_path,
                    exc_info=True,
                )
                raise
            time.sleep(0.05 * (attempt + 1))
        finally:
            conn.close()
    if last_err is not None:
        raise last_err


def save_in_conn(
    conn: sqlite3.Connection,
    *,
    is_tombstoned_fn: Callable[..., bool],
    find_similar_fn: Callable[..., List[Dict[str, Any]]],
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
    supersedes_id: Optional[int] = None,
    supersedes_key: Optional[str] = None,
    valid_until: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """Persist, update, conflict-check, or similarity-merge one memory row inside a transaction."""
    cat = (category or "").strip().lower()
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    ev_text = (evidence or "").strip()[:500] if evidence is not None else ""
    c_hash = content_hash(clean_content)
    t_hash = content_hash(clean_title) if len(clean_title) >= 8 else ""

    if respect_tombstones and is_tombstoned_fn(conn, clean_content, clean_title if len(clean_title) >= 8 else None):
        return {"skipped": True, "reason": "tombstoned", "title": clean_title}, "skipped"

    clean_scope = normalize_scope(scope)
    clean_key = (key or "").strip().lower() or None
    clean_tags = normalize_tags(tags)
    clean_imp = max(1, min(5, int(importance)))
    sim_mode = (on_similar or "ignore").strip().lower()
    clean_source = (source_doc or "").strip() if source_doc is not None else None
    clean_rev = (revision or "").strip() if revision is not None else None
    clean_idem = (idempotency_key or "").strip() or None
    clean_valid_until = (valid_until or "").strip() or None
    now = utc_now_iso()

    if clean_idem:
        idem_row = conn.execute(
            "SELECT * FROM memories WHERE idempotency_key = ?",
            (clean_idem,),
        ).fetchone()
        if idem_row is not None:
            return row_to_dict(idem_row), "idempotent_hit"

    superseded_target = None
    if supersedes_id is not None:
        superseded_target = conn.execute("SELECT * FROM memories WHERE id = ?", (int(supersedes_id),)).fetchone()
        if superseded_target is None:
            raise ValueError(f"Memory #{int(supersedes_id)} to supersede not found")
    elif supersedes_key and str(supersedes_key).strip():
        superseded_target = conn.execute(
            "SELECT * FROM memories WHERE key = ?",
            (str(supersedes_key).strip().lower(),),
        ).fetchone()
        if superseded_target is None:
            raise ValueError(f"Memory key '{supersedes_key}' to supersede not found")

    if superseded_target is not None:
        st_keys = superseded_target.keys()
        st_protected = bool(superseded_target["protected"]) if "protected" in st_keys else False
        st_source = (superseded_target["source_doc"] or "") if "source_doc" in st_keys else ""
        st_rev = (superseded_target["revision"] or "") if "revision" in st_keys else ""
        if st_protected and not allow_protected_update:
            has_new_rev = bool(clean_rev and clean_rev != st_rev)
            same_source_ok = (not st_source) or (not clean_source) or (clean_source == st_source)
            if not (has_new_rev and same_source_ok):
                return {
                    "blocked": True,
                    "reason": "protected_memory",
                    "id": int(superseded_target["id"]),
                    "key": superseded_target["key"],
                    "title": superseded_target["title"],
                    "source_doc": st_source,
                    "revision": st_rev,
                }, "blocked_protected"

    sup_id_val = int(superseded_target["id"]) if superseded_target is not None else None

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

        existing_keys = existing.keys()
        existing_protected = bool(existing["protected"]) if "protected" in existing_keys else False
        existing_source = (existing["source_doc"] or "") if "source_doc" in existing_keys else ""
        existing_rev = (existing["revision"] or "") if "revision" in existing_keys else ""
        existing_idem = existing["idempotency_key"] if "idempotency_key" in existing_keys else None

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
        merged_sup_id = sup_id_val if (sup_id_val is not None and sup_id_val != row_id) else (
            existing["supersedes_id"] if "supersedes_id" in existing_keys else None
        )
        merged_valid_until = (
            (existing["valid_until"] if "valid_until" in existing_keys else None)
            if valid_until is None
            else clean_valid_until
        )
        conn.execute(
            """
            UPDATE memories
            SET key = ?, category = ?, scope = ?, title = ?, content = ?,
                evidence = ?, tags = ?, importance = ?, updated_at = ?, archived_at = NULL,
                protected = ?, source_doc = ?, revision = ?, idempotency_key = ?,
                supersedes_id = ?, valid_until = ?
            WHERE id = ?
            """,
            (
                merged_key, cat, clean_scope, clean_title, clean_content,
                merged_evidence, clean_tags, clean_imp, now,
                merged_protected, merged_source, merged_rev, merged_idem,
                merged_sup_id, merged_valid_until, row_id,
            ),
        )
        sync_fts(conn, row_id, merged_key, clean_title, clean_content, clean_tags, cat, merged_evidence)
        action = "updated"
    else:
        similar_matches: List[Dict[str, Any]] = []
        if sim_mode in ("merge", "conflict"):
            similar_matches = find_similar_fn(
                conn,
                title=clean_title,
                content=clean_content,
                category=cat,
                scope=clean_scope,
                include_global=(clean_scope != "global"),
                threshold=similarity_threshold,
                limit=5,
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
            mt_keys = merge_target.keys()
            mt_protected = bool(merge_target["protected"]) if "protected" in mt_keys else False
            if mt_protected and not allow_protected_update:
                return {
                    "blocked": True,
                    "reason": "protected_memory",
                    "id": int(merge_target["id"]),
                    "key": merge_target["key"],
                    "title": merge_target["title"],
                    "source_doc": (merge_target["source_doc"] or "") if "source_doc" in mt_keys else "",
                    "revision": (merge_target["revision"] or "") if "revision" in mt_keys else "",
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
            sync_fts(conn, row_id, merged_key, merged_title, merged_content, merged_tags, merge_target["category"], merged_evidence)
            action = "merged"
        else:
            cur = conn.execute(
                """
                INSERT INTO memories(
                    key, category, scope, title, content, evidence, tags, importance,
                    created_at, updated_at, protected, source_doc, revision, idempotency_key,
                    supersedes_id, valid_until
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_key, cat, clean_scope, clean_title, clean_content, ev_text, clean_tags, clean_imp,
                    now, now, 1 if protected else 0, clean_source or "", clean_rev or "", clean_idem,
                    sup_id_val, clean_valid_until,
                ),
            )
            row_id = int(cur.lastrowid)
            sync_fts(conn, row_id, clean_key, clean_title, clean_content, clean_tags, cat, ev_text)
            action = "created"

    if superseded_target is not None and row_id != int(superseded_target["id"]):
        conn.execute(
            "UPDATE memories SET valid_until = COALESCE(valid_until, ?), superseded_by = ?, updated_at = ? WHERE id = ?",
            (now, row_id, now, int(superseded_target["id"])),
        )

    row = conn.execute("SELECT * FROM memories WHERE id = ?", (row_id,)).fetchone()
    return row_to_dict(row), action


def promote_in_conn(
    conn: sqlite3.Connection,
    *,
    memory_id: int,
    importance: int = 4,
) -> Optional[Dict[str, Any]]:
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
    sync_fts(conn, row["id"], row["key"], row["title"], row["content"], new_tags, row["category"], row["evidence"] or "")
    updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
    return row_to_dict(updated)


def delete_in_conn(
    conn: sqlite3.Connection,
    *,
    add_tombstone_fn: Callable[..., Optional[str]],
    memory_id: Optional[int] = None,
    key: Optional[str] = None,
    forget: bool = False,
    force: bool = False,
) -> Optional[Dict[str, Any]]:
    if memory_id is None and not (key and key.strip()):
        raise ValueError("Provide either id or key to delete a memory")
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
        add_tombstone_fn(conn, row["content"], row["title"][:100], now_iso=now)
        if len((row["title"] or "").strip()) >= 8:
            add_tombstone_fn(conn, row["title"], row["title"][:100], now_iso=now)

    conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
    conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row["id"],))
    deleted = row_to_dict(row)
    deleted["forgotten"] = bool(forget)
    return deleted


def query_by_source_in_conn(
    conn: sqlite3.Connection,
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
    rows = conn.execute(
        f"SELECT * FROM memories WHERE {' AND '.join(clauses)} ORDER BY importance DESC, updated_at DESC LIMIT ?",
        params,
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def record_hits_in_conn(
    conn: sqlite3.Connection,
    ids: List[int],
    *,
    hit_kind: str = "use",
) -> None:
    clean = [int(i) for i in ids]
    if not clean:
        return
    now = utc_now_iso()
    placeholders = ",".join("?" for _ in clean)
    kind_col = "inject_count" if str(hit_kind).strip().lower() == "inject" else "use_count"
    conn.execute(
        f"UPDATE memories SET hit_count = hit_count + 1, {kind_col} = {kind_col} + 1, last_accessed_at = ? "
        f"WHERE id IN ({placeholders})",
        [now, *clean],
    )


def get_evolution_chain_in_conn(
    conn: sqlite3.Connection,
    *,
    memory_id: Optional[int] = None,
    key: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return the chronological evolution timeline `[earliest, ..., current]` linked via `supersedes_id`/`superseded_by`."""
    if memory_id is not None:
        start = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
    elif key and str(key).strip():
        start = conn.execute("SELECT * FROM memories WHERE key = ?", (str(key).strip().lower(),)).fetchone()
    else:
        raise ValueError("Provide either id or key to inspect evolution history")
    if start is None:
        return []

    # Walk backward to earliest ancestor (cycle-safe).
    visited_back = {int(start["id"])}
    root = start
    while True:
        prev_id = root["supersedes_id"] if "supersedes_id" in root.keys() else None
        if prev_id is None or int(prev_id) in visited_back:
            break
        prev_row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(prev_id),)).fetchone()
        if prev_row is None:
            break
        visited_back.add(int(prev_row["id"]))
        root = prev_row

    # Walk forward to collect the ordered chain.
    chain: List[Dict[str, Any]] = []
    visited_fwd = set()
    cur = root
    while cur is not None and int(cur["id"]) not in visited_fwd:
        cid = int(cur["id"])
        visited_fwd.add(cid)
        chain.append(row_to_dict(cur))
        next_id = cur["superseded_by"] if "superseded_by" in cur.keys() else None
        next_row = None
        if next_id is not None:
            next_row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(next_id),)).fetchone()
        if next_row is None:
            next_row = conn.execute(
                "SELECT * FROM memories WHERE supersedes_id = ? ORDER BY id ASC LIMIT 1",
                (cid,),
            ).fetchone()
        cur = next_row
    return chain
