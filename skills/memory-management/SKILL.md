---
name: memory-management
description: >-
  Review, audit, organize, deduplicate, prune, or export cross-conversation
  memories stored in Memory Vault. Use when the user asks to inspect what is
  remembered, review auto-captured memories, clean up outdated preferences or
  pitfalls, resolve conflicting memories, or view MEMORIES.md.
---

# Memory Vault Management

Use this workflow whenever the user wants to inspect, tidy up, audit, or export their cross-conversation memories.

## 1. Inspect Current Vault

1. Call `memory_stats` to see total count, category breakdown, workspace scopes, DB path (`~/.gemini/memory-vault/memories.db`), and live Markdown mirror path (`~/.gemini/memory-vault/MEMORIES.md`).
2. Call `memory_list` (filtered by `category` / `scope` as needed) to inspect stored entries.

Present memories grouped cleanly by category (`偏好`, `踩坑`, `决策`, `背景`) with `#id`, `key`, `scope`, `★importance`, `hits`, and `title`. Call out any entries tagged `auto-captured` so the user can quickly promote, refine, or delete them.

## 2. Audit & Cleanup Checklist

When asked to organize or clean up memories:

1. **Refine `auto-captured` entries**: Convert useful `auto.pref.*` / `auto.pitfall.*` entries into clean semantic keys (`pref.*` / `pitfall.*`) with distilled wording via `memory_save`, and delete the raw `auto.*` record via `memory_delete`.
2. **Duplicate / Overlapping entries**: Merge entries covering the same topic into one clean entry, then delete redundancies.
3. **Conflicting preferences**: Point out contradictions and ask the user which rule wins before deleting the obsolete one.
4. **Importance calibration**:
   - `★5`: Strictly core redlines / universal preferences (injected in full at `SessionStart`).
   - `★4`: High-value preferences & frequent pitfalls (injected as compact 1-line index at `SessionStart`).
   - `★3`: Specialized pitfalls (auto-recalled dynamically via `PreInvocation` / `memory_search`).
   - `★2`: Raw `auto-captured` pitfalls from the background collector — never injected at `SessionStart`; recalled only on concrete relevance. Promote good ones (rewrite key/wording, raise to `★3`/`★4`) and delete the rest.
5. **Stale noise**: Flag old entries with `hit_count == 0` that look like one-off instructions and confirm with the user before deleting.

## 3. Markdown Mirror & Export

Every `memory_save` and `memory_delete` automatically refreshes `~/.gemini/memory-vault/MEMORIES.md`. Share a clickable file link to it directly, or call `memory_export_markdown` to write a filtered export to a custom path.
