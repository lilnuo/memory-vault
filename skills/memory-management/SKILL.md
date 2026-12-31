---
name: memory-management
description: >-
  Review, audit, organize, deduplicate, archive, prune, or export cross-conversation
  memories stored in Memory Vault. Use when the user asks to inspect what is
  remembered, review auto-captured or archived memories, clean up outdated preferences
  or pitfalls, resolve conflicting memories, export anonymized runtime stats, or view MEMORIES.md.
---

# Memory Vault Management

Use this workflow whenever the user wants to inspect, tidy up, audit, archive, or export their cross-conversation memories.

## 1. Inspect Current Vault

1. Call `memory_stats` (or `memory_stats(anonymized_report=true)` when sharing metrics) to inspect active count, archived count, observation pool count, tombstone count, category/scope breakdown, and mirror path (`~/.gemini/memory-vault/MEMORIES.md`).
2. Call `memory_list` (filtered by `category` / `scope` / `only_auto` / `only_archived` as needed) and `memory_observations(action="list")` to inspect pending candidates.

Present memories grouped cleanly by category (`偏好`, `踩坑`, `决策`, `背景`) with `#id`, `key`, `scope`, `★importance`, `hits`, `evidence` (if present), and `title`. Call out any entries tagged `auto-captured` so the user can promote, refine, archive, or delete them.

## 2. Audit & Cleanup Checklist

When asked to organize or clean up memories:

1. **Refine `auto-captured` entries**: Convert useful `auto.pitfall.*` entries into clean semantic keys (`pitfall.*`) with distilled wording + `evidence` anchor via `memory_save`, and delete the raw `auto.*` record via `memory_delete`.
2. **Duplicate / Overlapping entries**: Merge entries covering the same topic using `memory_save(..., key=..., on_similar="merge")`, then delete redundancies.
3. **Verify evidence anchors**: Flag `pitfall` / `decision` entries lacking concrete command, file, or error evidence anchors and ask whether to enrich, archive, or drop them.
4. **Importance calibration**:
   - `★5`: Strictly core redlines / universal preferences (injected in full at `SessionStart`, permanently exempt from archiving).
   - `★4`: High-value preferences & frequent pitfalls (injected as compact 1-line index at `SessionStart`, exempt from auto-archiving).
   - `★3`: Specialized pitfalls (auto-recalled dynamically via `PreInvocation` / `memory_search`).
   - `★2`: Raw `auto-captured` pitfalls from the background collector — never injected at `SessionStart`; recalled only on concrete relevance.
5. **Cold archiving & purging**: Use `memory_archive(action="sweep", dry_run=true)` to preview stale zero-hit entries before archiving; use `memory_archive(action="restore", id=...)` to recover useful cold entries, or `memory_archive(action="purge", ...)` / `memory_delete(..., forget=true)` to clean up permanently.

## 3. Markdown Mirror & Export

Every active write/archive/delete automatically refreshes `~/.gemini/memory-vault/MEMORIES.md`. Share a clickable file link to it directly, or call `memory_export_markdown` to write a filtered export to a custom path.
