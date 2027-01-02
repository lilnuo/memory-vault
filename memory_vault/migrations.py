"""SQLite schema DDL, read-only readiness probe, and incremental PRAGMA user_version migrations."""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Callable, Optional

from memory_vault.logger import log_event
from memory_vault.tokenizer import resolve_effective_home

SCHEMA_VERSION = 6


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


def init_schema(
    db_path: Path,
    *,
    rebuild_fts_fn: Callable[[sqlite3.Connection], int],
) -> None:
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
                    rebuilt = rebuild_fts_fn(conn)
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
                        rebuilt = rebuild_fts_fn(conn)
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
