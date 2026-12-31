"""SQLite connection management, PRAGMA user_version incremental migrations, and multi-column FTS5 sync."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from memory_vault.logger import log_event
from memory_vault.tokenizer import resolve_effective_home, tokenize_for_index

SCHEMA_VERSION = 5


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
            idempotency_key TEXT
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


def init_schema(db_path: Path) -> None:
    """Initialize SQLite WAL mode and execute incremental `PRAGMA user_version` migrations."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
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

                # v1.3.1 idempotent hygiene: migrate stray $HOME-scoped entries to 'global'.
                home = resolve_effective_home()
                if home is not None:
                    conn.execute("UPDATE memories SET scope = 'global' WHERE scope = ?", (str(home),))
                    conn.execute("UPDATE observations SET scope = 'global' WHERE scope = ?", (str(home),))

                # v4 migration: upgrade single-column FTS5 (`tokens`) to multi-column (`header_tokens`, `body_tokens`).
                fts_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(memories_fts)").fetchall()
                }
                needs_fts_upgrade = user_version < SCHEMA_VERSION or "header_tokens" not in fts_cols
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
