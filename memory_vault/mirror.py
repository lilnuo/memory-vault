"""Atomic Markdown mirror writes, hash-guarded bidirectional sync, export path whitelisting, and rendering."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from memory_vault.db import row_to_dict, sync_fts
from memory_vault.logger import log_event
from memory_vault.tokenizer import (
    VALID_CATEGORIES,
    contains_secret,
    normalize_scope,
    resolve_effective_home,
    utc_now_iso,
)

ENTRY_HEADER_RE = re.compile(r"^###\s+#(\d+)\s+(.*?)\s+\(★([1-5])\s*·\s*([^)]+)\)\s*$")
EVIDENCE_LINE_RE = re.compile(r"^>\s*Evidence:\s*(.+?)\s*$")
PREVIEW_MIRROR_NAME = "MEMORIES.vault.md"


def mirror_content_sha256(text: str) -> str:
    """Compute a line-ending-normalized SHA-256 digest for mirror drift detection."""
    normalized = (text or "").replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@contextmanager
def _mirror_lock(db_path: Path) -> Iterator[None]:
    """Serialize mirror hash-check + atomic write + meta update across concurrent processes."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.parent / "mirror.lock"
    fh = open(lock_path, "a+")
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except ImportError:  # non-POSIX: best effort
            pass
        yield
    finally:
        fh.close()


def write_file_atomic(target_path: Path, text: str) -> None:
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


def refresh_mirror_guarded(
    *,
    db_path: Path,
    mirror_path: Path,
    render_fn: Callable[[], str],
    get_meta_fn: Callable[[str], Optional[str]],
    set_meta_fn: Callable[[str, str], None],
    force: bool = False,
) -> Dict[str, Any]:
    """Refresh `MEMORIES.md` only when untouched since last engine write (or when `force=True`).

    On manual edit drift, preserves `MEMORIES.md`, marks `vault_meta["mirror_dirty"]="1"`,
    and writes the latest DB snapshot to `MEMORIES.vault.md`.
    """
    with _mirror_lock(db_path):
        last_sha = get_meta_fn("last_mirror_sha256")
        if not force and last_sha and mirror_path.is_file():
            disk_sha = mirror_content_sha256(mirror_path.read_text(encoding="utf-8"))
            if disk_sha != last_sha:
                preview_path = mirror_path.with_name(PREVIEW_MIRROR_NAME)
                md = render_fn()
                write_file_atomic(preview_path, md)
                set_meta_fn("mirror_dirty", "1")
                log_event(
                    "mirror_manual_edit_detected",
                    component="mirror",
                    level=logging.WARNING,
                    db_path=db_path,
                    mirror_path=str(mirror_path),
                    preview_path=str(preview_path),
                )
                return {
                    "status": "dirty_preserved",
                    "mirror_path": str(mirror_path),
                    "preview_path": str(preview_path),
                }

        md = render_fn()
        write_file_atomic(mirror_path, md)
        set_meta_fn("last_mirror_sha256", mirror_content_sha256(md))
        set_meta_fn("mirror_dirty", "0")
        preview_path = mirror_path.with_name(PREVIEW_MIRROR_NAME)
        try:
            preview_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "status": "updated",
            "mirror_path": str(mirror_path),
        }


def parse_markdown_entries(md_text: str) -> List[Dict[str, Any]]:
    """Parse structured `### #<id> <title> (★<imp> · ...)` entries emitted by `render_markdown`."""
    entries: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    body_lines: List[str] = []

    def _flush() -> None:
        nonlocal current, body_lines
        if current is None:
            return
        evidence: Optional[str] = None
        content_lines: List[str] = []
        for raw_ln in body_lines:
            ev_match = EVIDENCE_LINE_RE.match(raw_ln.strip())
            if ev_match and evidence is None:
                ev_val = ev_match.group(1).strip()
                if len(ev_val) >= 2 and ev_val.startswith("`") and ev_val.endswith("`"):
                    ev_val = ev_val[1:-1]
                evidence = ev_val.strip()
                continue
            content_lines.append(raw_ln)

        while content_lines and not content_lines[0].strip():
            content_lines.pop(0)
        while content_lines and not content_lines[-1].strip():
            content_lines.pop()

        current["content"] = "\n".join(content_lines).strip()
        current["evidence"] = "" if evidence is None else evidence
        entries.append(current)
        current = None
        body_lines = []

    for line in (md_text or "").replace("\r\n", "\n").splitlines():
        header_match = ENTRY_HEADER_RE.match(line)
        if header_match:
            _flush()
            current = {
                "id": int(header_match.group(1)),
                "title": header_match.group(2).strip(),
                "importance": int(header_match.group(3)),
            }
            body_lines = []
        elif line.startswith("## "):
            _flush()
        elif current is not None:
            body_lines.append(line)

    _flush()
    return entries


def sync_from_markdown_in_store(
    store: Any,
    *,
    md_path: Optional[Path] = None,
    dry_run: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Parse manual edits in `MEMORIES.md` (or `md_path`) and apply safe updates back into SQLite."""
    target = Path(md_path).expanduser().resolve() if md_path else store.mirror_path
    if not target.is_file():
        raise FileNotFoundError(f"Markdown mirror file not found: {target}")

    entries = parse_markdown_entries(target.read_text(encoding="utf-8"))
    changes: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    unchanged_count = 0
    now = utc_now_iso()

    with store._connect(immediate=not dry_run) as conn:
        for entry in entries:
            mid = int(entry["id"])
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND archived_at IS NULL",
                (mid,),
            ).fetchone()
            if row is None:
                skipped.append({"id": mid, "reason": "not_found"})
                continue

            new_title = (entry.get("title") or "").strip()
            new_content = (entry.get("content") or "").strip()
            new_evidence = (entry.get("evidence") or "").strip()[:500]
            if not new_title or not new_content:
                skipped.append({"id": mid, "reason": "empty_title_or_content"})
                continue

            old_title = (row["title"] or "").strip()
            old_content = (row["content"] or "").strip()
            old_evidence = (row["evidence"] or "").strip()

            fields_changed: List[str] = []
            if new_title != old_title:
                fields_changed.append("title")
            if new_content != old_content:
                fields_changed.append("content")
            if new_evidence != old_evidence:
                fields_changed.append("evidence")

            if not fields_changed:
                unchanged_count += 1
                continue

            if contains_secret(f"{new_title}\n{new_content}\n{new_evidence}"):
                blocked.append({"id": mid, "title": old_title, "reason": "secret_detected"})
                continue

            row_protected = bool(row["protected"]) if "protected" in row.keys() else False
            if row_protected and not force:
                blocked.append({"id": mid, "title": old_title, "reason": "protected_memory"})
                continue

            changes.append(
                {
                    "id": mid,
                    "old_title": old_title,
                    "new_title": new_title,
                    "fields_changed": fields_changed,
                }
            )
            if not dry_run:
                conn.execute(
                    "UPDATE memories SET title = ?, content = ?, evidence = ?, updated_at = ? WHERE id = ?",
                    (new_title, new_content, new_evidence, now, mid),
                )
                sync_fts(
                    conn,
                    mid,
                    row["key"],
                    new_title,
                    new_content,
                    row["tags"] or "",
                    row["category"],
                    new_evidence,
                )
                updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                store._sync_retriever_upsert(conn, row_to_dict(updated_row))

    mirror_synced = False
    is_default_mirror = target.resolve() == store.mirror_path.resolve()
    if not dry_run and is_default_mirror and (not blocked or force):
        res = store._refresh_mirror_safe(force=True)
        mirror_synced = res.get("status") == "updated"

    return {
        "dry_run": bool(dry_run),
        "path": str(target),
        "parsed_count": len(entries),
        "updated_count": len(changes),
        "unchanged_count": unchanged_count,
        "changes": changes,
        "blocked": blocked,
        "skipped": skipped,
        "mirror_synced": mirror_synced,
    }


def validate_export_path(
    output_path: Path,
    *,
    db_path: Path,
    scopes: Optional[Sequence[str]] = None,
) -> Path:
    target = Path(output_path).expanduser().resolve()
    allowed_roots: List[Path] = [db_path.parent.resolve()]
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


def render_markdown(
    items: Sequence[Dict[str, Any]],
    *,
    db_path: Path,
    archived_total: int = 0,
) -> str:
    lines: List[str] = [
        "# Memory Vault",
        "",
        f"- Updated at (UTC): `{utc_now_iso()}`",
        f"- Database: `{db_path}`",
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

    return "\n".join(lines).strip() + "\n"


def export_markdown(
    items: Sequence[Dict[str, Any]],
    *,
    db_path: Path,
    archived_total: int = 0,
    output_path: Optional[Path] = None,
    scopes: Optional[Sequence[str]] = None,
    enforce_path_whitelist: bool = True,
) -> Tuple[str, Optional[Path]]:
    validated_target: Optional[Path] = None
    if output_path is not None:
        if enforce_path_whitelist:
            validated_target = validate_export_path(output_path, db_path=db_path, scopes=scopes)
        else:
            validated_target = Path(output_path).expanduser().resolve()

    md = render_markdown(items, db_path=db_path, archived_total=archived_total)
    saved_path: Optional[Path] = None
    if validated_target is not None:
        write_file_atomic(validated_target, md)
        saved_path = validated_target
    return md, saved_path
