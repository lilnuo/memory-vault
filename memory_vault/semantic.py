"""Optional local semantic retrieval (`sqlite-vec` / Ollama / fastembed / stdlib cosine fallback).

Strictly zero third-party imports at module load time so core Memory Vault remains 100% stdlib.
Install optional accelerators via: `pip install "memory-vault[semantic]"`.
"""
from __future__ import annotations

import array
import json
import math
import sqlite3
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, runtime_checkable

from memory_vault.db import row_to_dict
from memory_vault.search import build_scope_filter_clause
from memory_vault.tokenizer import VALID_CATEGORIES, utc_now_iso


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Minimal embedding provider interface for pluggable local/remote dense encoders."""

    dimension: int

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        ...


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 0.0:
        return [0.0 for _ in vec]
    return [float(x) / norm for x in vec]


def _pack_f32(vec: Sequence[float]) -> bytes:
    arr = array.array("f", _l2_normalize(vec))
    return arr.tobytes()


def _unpack_f32(blob: bytes) -> array.array:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(float(x) * float(y) for x, y in zip(a, b))


class OllamaEmbeddingProvider:
    """Zero-dependency stdlib HTTP client calling a local Ollama `/api/embed` endpoint."""

    def __init__(
        self,
        *,
        model: str = "nomic-embed-text",
        base_url: str = "http://127.0.0.1:11434",
        dimension: int = 768,
        timeout: float = 15.0,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.dimension = int(dimension)
        self.timeout = float(timeout)

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        if not texts:
            return []
        payload = json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"Failed to contact local Ollama embedding endpoint ({self.base_url}): {exc}"
            ) from exc
        raw = data.get("embeddings") or []
        if len(raw) != len(texts):
            raise RuntimeError("Ollama /api/embed returned unexpected embedding count.")
        self.dimension = len(raw[0]) if raw else self.dimension
        return [_l2_normalize(v) for v in raw]


class FastEmbedProvider:
    """Lazy wrapper around `fastembed` ONNX embeddings (only imported on instantiation)."""

    def __init__(self, model_name: str = "BAAI/bge-small-zh-v1.5") -> None:
        try:
            from fastembed import TextEmbedding  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                'FastEmbedProvider requires optional dependencies: pip install "memory-vault[semantic]"'
            ) from exc
        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name)
        sample = list(self._model.embed(["dimension probe"]))[0]
        self.dimension = len(sample)

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        if not texts:
            return []
        return [_l2_normalize([float(x) for x in v]) for v in self._model.embed(list(texts))]


def ensure_embeddings_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_embeddings (
            memory_id INTEGER PRIMARY KEY,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def _try_load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    try:
        import sqlite_vec  # type: ignore[import-not-found]
    except ImportError:
        return False
    if not hasattr(conn, "enable_load_extension"):
        return False
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except sqlite3.Error:
        try:
            conn.enable_load_extension(False)
        except sqlite3.Error:
            pass
        return False


def _memory_text_for_embedding(memory: Dict[str, Any]) -> str:
    tags = ", ".join(memory.get("tags") or [])
    parts = [
        str(memory.get("title") or "").strip(),
        str(memory.get("content") or "").strip(),
        f"tags: {tags}" if tags else "",
        str(memory.get("evidence") or "").strip(),
    ]
    return "\n".join(p for p in parts if p)


class SqliteVecRetriever:
    """Dual-path semantic `Retriever` storing float32 vectors inside SQLite.

    Uses `sqlite-vec` (`vec0`) automatically when installed; otherwise falls back to exact
    pure-Python cosine similarity over L2-normalized `array('f')` BLOBs (zero C-extension requirement).
    """

    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        model_label: Optional[str] = None,
        min_score: float = 0.25,
    ) -> None:
        self.provider = provider
        self.model_label = model_label or getattr(provider, "model", None) or getattr(
            provider, "model_name", provider.__class__.__name__
        )
        self.min_score = float(min_score)

    def _sync_vec0_upsert(self, conn: sqlite3.Connection, memory_id: int, blob: bytes, dim: int) -> None:
        if not _try_load_sqlite_vec(conn):
            return
        try:
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec0 USING vec0("
                f"memory_id INTEGER PRIMARY KEY, embedding float[{int(dim)}])"
            )
            conn.execute("DELETE FROM memory_vec0 WHERE memory_id = ?", (int(memory_id),))
            conn.execute(
                "INSERT INTO memory_vec0(memory_id, embedding) VALUES (?, ?)",
                (int(memory_id), blob),
            )
        except sqlite3.Error:
            pass

    def _query_vec0_candidates(
        self,
        conn: sqlite3.Connection,
        q_blob: bytes,
        q_dim: int,
        *,
        where: str,
        params: List[Any],
        limit: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Attempt `sqlite-vec` KNN query when extension & single-model `memory_vec0` are ready."""
        if not _try_load_sqlite_vec(conn):
            return None
        has_vec0 = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_vec0'"
        ).fetchone()
        if has_vec0 is None:
            return None
        # Ensure `memory_vec0` only contains vectors for this model and dimension.
        other = conn.execute(
            "SELECT 1 FROM memory_embeddings WHERE model != ? OR dim != ? LIMIT 1",
            (str(self.model_label), q_dim),
        ).fetchone()
        if other is not None:
            return None
        k_val = max(int(limit) * 4, 32)
        try:
            knn_rows = conn.execute(
                "SELECT memory_id, distance FROM memory_vec0 WHERE embedding MATCH ? AND k = ?",
                (q_blob, k_val),
            ).fetchall()
        except sqlite3.Error:
            return None
        if not knn_rows:
            return []
        dist_map = {int(r[0]): float(r[1]) for r in knn_rows}
        id_ph = ",".join("?" for _ in dist_map)
        rows = conn.execute(
            f"""
            SELECT m.*
            FROM memory_embeddings e
            JOIN memories m ON m.id = e.memory_id
            WHERE {where} AND m.id IN ({id_ph})
            """,
            [*params, *dist_map.keys()],
        ).fetchall()
        if len(rows) < limit and len(knn_rows) >= k_val:
            # Post-filter trimmed too aggressively; fall back to exact full scan.
            return None
        scored: List[Dict[str, Any]] = []
        for row in rows:
            dist = dist_map[int(row["id"])]
            sim = max(-1.0, min(1.0, 1.0 - (dist * dist) / 2.0))
            if sim < self.min_score:
                continue
            item = row_to_dict(row)
            item["semantic_score"] = round(float(sim), 4)
            item["rank_score"] = float(sim)
            item["matched_terms"] = []
            item["specific_matched_terms"] = []
            item["header_specific_hits"] = []
            item["match_count"] = 0
            item["specific_match_count"] = 0
            item["independent_specific_count"] = 0
            item["unmatched_query_idents"] = []
            item["unmatched_header_idents"] = []
            item["retrieval_sources"] = ["semantic"]
            scored.append(item)
        scored.sort(key=lambda r: (r["semantic_score"], r["importance"], r["updated_at"]), reverse=True)
        return scored[: max(1, min(50, int(limit)))]

    def _sync_vec0_delete(self, conn: sqlite3.Connection, memory_id: int) -> None:
        if not _try_load_sqlite_vec(conn):
            return
        try:
            conn.execute("DELETE FROM memory_vec0 WHERE memory_id = ?", (int(memory_id),))
        except sqlite3.Error:
            pass

    def on_upsert(self, conn: sqlite3.Connection, memory: Dict[str, Any]) -> None:
        ensure_embeddings_table(conn)
        text = _memory_text_for_embedding(memory)
        if not text:
            return
        vec = self.provider.embed([text])[0]
        blob = _pack_f32(vec)
        dim = len(vec)
        now = utc_now_iso()
        mid = int(memory["id"])
        conn.execute(
            """
            INSERT INTO memory_embeddings(memory_id, model, dim, vec, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET
                model = excluded.model, dim = excluded.dim, vec = excluded.vec, updated_at = excluded.updated_at
            """,
            (mid, str(self.model_label), dim, blob, now),
        )
        self._sync_vec0_upsert(conn, mid, blob, dim)

    def on_delete(self, conn: sqlite3.Connection, memory_id: int) -> None:
        ensure_embeddings_table(conn)
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (int(memory_id),))
        self._sync_vec0_delete(conn, int(memory_id))

    def backfill(self, store: Any, *, batch_size: int = 32, include_archived: bool = False) -> int:
        """Compute and persist embeddings for existing memories lacking a vector."""
        rows = store.list_memories(
            include_archived=include_archived,
            include_superseded=False,
            limit=None,
        )
        if not rows:
            return 0
        with store._connect() as conn:
            ensure_embeddings_table(conn)
            existing = {
                int(r["memory_id"])
                for r in conn.execute(
                    "SELECT memory_id FROM memory_embeddings WHERE model = ?",
                    (str(self.model_label),),
                ).fetchall()
            }
        missing = [r for r in rows if int(r["id"]) not in existing]
        if not missing:
            return 0
        updated = 0
        step = max(1, int(batch_size))
        for start in range(0, len(missing), step):
            chunk = missing[start : start + step]
            texts = [_memory_text_for_embedding(m) for m in chunk]
            vecs = self.provider.embed(texts)
            now = utc_now_iso()
            with store._connect(immediate=True) as conn:
                ensure_embeddings_table(conn)
                for mem, vec in zip(chunk, vecs):
                    blob = _pack_f32(vec)
                    dim = len(vec)
                    mid = int(mem["id"])
                    conn.execute(
                        """
                        INSERT INTO memory_embeddings(memory_id, model, dim, vec, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(memory_id) DO UPDATE SET
                            model = excluded.model, dim = excluded.dim, vec = excluded.vec, updated_at = excluded.updated_at
                        """,
                        (mid, str(self.model_label), dim, blob, now),
                    )
                    self._sync_vec0_upsert(conn, mid, blob, dim)
                    updated += 1
        return updated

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
        clean_q = (query or "").strip()
        if not clean_q:
            return []
        table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_embeddings'"
        ).fetchone()
        if table_exists is None:
            return []

        q_vec = _l2_normalize(self.provider.embed([clean_q])[0])
        q_dim = len(q_vec)
        q_blob = array.array("f", q_vec).tobytes()

        clauses: List[str] = ["e.model = ?", "e.dim = ?"]
        params: List[Any] = [str(self.model_label), q_dim]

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
        vec0_hits = self._query_vec0_candidates(
            conn,
            q_blob,
            q_dim,
            where=where,
            params=params,
            limit=limit,
        )
        if vec0_hits is not None:
            return vec0_hits

        rows = conn.execute(
            f"""
            SELECT m.*, e.vec AS emb_vec
            FROM memory_embeddings e
            JOIN memories m ON m.id = e.memory_id
            WHERE {where}
            """,
            params,
        ).fetchall()

        scored: List[Dict[str, Any]] = []
        for row in rows:
            emb = _unpack_f32(row["emb_vec"])
            sim = _dot(q_vec, emb)
            if sim < self.min_score:
                continue
            item = row_to_dict(row)
            item["semantic_score"] = round(float(sim), 4)
            item["rank_score"] = float(sim)
            item["matched_terms"] = []
            item["specific_matched_terms"] = []
            item["header_specific_hits"] = []
            item["match_count"] = 0
            item["specific_match_count"] = 0
            item["independent_specific_count"] = 0
            item["unmatched_query_idents"] = []
            item["unmatched_header_idents"] = []
            item["retrieval_sources"] = ["semantic"]
            scored.append(item)

        scored.sort(key=lambda r: (r["semantic_score"], r["importance"], r["updated_at"]), reverse=True)
        return scored[: max(1, min(50, int(limit)))]


__all__ = [
    "EmbeddingProvider",
    "FastEmbedProvider",
    "OllamaEmbeddingProvider",
    "SqliteVecRetriever",
    "ensure_embeddings_table",
]
