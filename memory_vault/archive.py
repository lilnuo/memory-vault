"""Cold archiving lifecycle, vault statistics, and anonymized runtime report generation."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from memory_vault.db import row_to_dict, sync_fts
from memory_vault.tokenizer import _days_since, content_hash, format_startup_bundle, utc_now_iso


def archive_in_conn(
    conn: sqlite3.Connection,
    *,
    memory_id: Optional[int] = None,
    key: Optional[str] = None,
    force: bool = False,
) -> Optional[Dict[str, Any]]:
    if memory_id is None and not (key and key.strip()):
        raise ValueError("Provide either id or key to archive a memory")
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
    return row_to_dict(updated)


def unarchive_in_conn(
    conn: sqlite3.Connection,
    *,
    memory_id: Optional[int] = None,
    key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if memory_id is None and not (key and key.strip()):
        raise ValueError("Provide either id or key to restore a memory")
    if memory_id is not None:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM memories WHERE key = ?", (key.strip().lower(),)).fetchone()
    if row is None:
        return None
    now = utc_now_iso()
    conn.execute("UPDATE memories SET archived_at = NULL, updated_at = ? WHERE id = ?", (now, row["id"]))
    sync_fts(
        conn,
        int(row["id"]),
        row["key"],
        row["title"],
        row["content"],
        row["tags"] or "",
        row["category"],
        row["evidence"] or "",
    )
    updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
    return row_to_dict(updated)


def auto_archive_stale_in_conn(
    conn: sqlite3.Connection,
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

    rows = conn.execute(
        "SELECT * FROM memories "
        "WHERE archived_at IS NULL AND superseded_by IS NULL AND valid_until IS NULL "
        "AND importance < 4 AND protected = 0 "
        "AND use_count = 0 AND (hit_count = 0 OR inject_count >= hit_count) "
        "ORDER BY updated_at ASC"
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
            item = row_to_dict(row)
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

    return {
        "dry_run": bool(dry_run),
        "archived_count": len(candidates),
        "archived_ids": [int(c["id"]) for c in candidates],
        "memories": candidates,
    }


def purge_archived_in_conn(
    conn: sqlite3.Connection,
    *,
    memory_id: Optional[int] = None,
    older_than_days: Optional[int] = None,
    forget: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    ref_now = now_dt or datetime.now(timezone.utc)
    purged: List[Dict[str, Any]] = []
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
        purged.append(row_to_dict(row))

    return {"purged_count": len(purged), "purged_ids": [p["id"] for p in purged], "forgotten": bool(forget)}


def stats_in_conn(
    conn: sqlite3.Connection,
    *,
    db_path: Path,
    mirror_path: Path,
) -> Dict[str, Any]:
    total = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE archived_at IS NULL AND superseded_by IS NULL AND valid_until IS NULL"
    ).fetchone()[0]
    archived_count = conn.execute("SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL").fetchone()[0]
    superseded_count = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE archived_at IS NULL AND (superseded_by IS NOT NULL OR valid_until IS NOT NULL)"
    ).fetchone()[0]
    auto_count = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE archived_at IS NULL AND superseded_by IS NULL AND valid_until IS NULL "
        "AND (',' || tags || ',') LIKE '%,auto-captured,%'"
    ).fetchone()[0]
    observing_count = conn.execute(
        "SELECT COUNT(*) FROM observations WHERE status = 'observing'"
    ).fetchone()[0]
    tombstones = conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0]
    by_cat = {
        r["category"]: r["cnt"]
        for r in conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM memories "
            "WHERE archived_at IS NULL AND superseded_by IS NULL AND valid_until IS NULL GROUP BY category"
        ).fetchall()
    }
    by_scope = {
        r["scope"]: r["cnt"]
        for r in conn.execute(
            "SELECT scope, COUNT(*) AS cnt FROM memories "
            "WHERE archived_at IS NULL AND superseded_by IS NULL AND valid_until IS NULL GROUP BY scope"
        ).fetchall()
    }
    return {
        "total": total,
        "archived_count": archived_count,
        "superseded_count": superseded_count,
        "total_including_archived": total + archived_count + superseded_count,
        "auto_captured": auto_count,
        "observing_count": observing_count,
        "tombstone_count": tombstones,
        "by_category": by_cat,
        "by_scope": by_scope,
        "db_path": str(db_path),
        "mirror_path": str(mirror_path),
    }


def build_runtime_report(
    conn: sqlite3.Connection,
    *,
    startup_bundle_fn: Callable[[], Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]],
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Export strictly anonymized daily runtime statistics (zero titles, contents, keys, or paths)."""
    ref_now = now_dt or datetime.now(timezone.utc)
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

    pinned, indexed = startup_bundle_fn()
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
