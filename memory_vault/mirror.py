"""Atomic Markdown mirror writes, export path whitelisting, and Markdown rendering."""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from memory_vault.tokenizer import VALID_CATEGORIES, normalize_scope, resolve_effective_home, utc_now_iso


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
