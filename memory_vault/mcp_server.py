#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import unquote

from memory_vault import __version__
from memory_vault.facets import assess_evidence
from memory_vault.logger import log_event
from memory_vault.mirror import render_markdown
from memory_vault.store import MemoryStore, VALID_CATEGORIES

SERVER_NAME = "memory-vault"
SERVER_VERSION = __version__
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

RESOURCES: List[Dict[str, Any]] = [
    {
        "uri": "memory://index",
        "name": "Active Memory Index",
        "description": "Compact index of active memories (#id [category/★importance] title (scope)).",
        "mimeType": "text/markdown",
    },
    {
        "uri": "memory://mirror",
        "name": "MEMORIES.md Snapshot",
        "description": "Full human-readable Markdown snapshot of all active memories.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "memory://stats",
        "name": "Vault Statistics",
        "description": "Live counts and breakdown for the local Memory Vault.",
        "mimeType": "application/json",
    },
]

RESOURCE_TEMPLATES: List[Dict[str, Any]] = [
    {
        "uriTemplate": "memory://item/{id}",
        "name": "Memory Item",
        "description": "Fetch a single memory and its evolution chain by numeric ID or semantic key.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "memory://scope/{name}",
        "name": "Scoped Memories",
        "description": "Render active memories for 'global' or a matching project scope name/path.",
        "mimeType": "text/markdown",
    },
]

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "memory_save",
        "description": (
            "Save or update a durable cross-conversation memory (user preference, technical pitfall, "
            "architecture decision, or long-term context). Providing a stable semantic `key` updates "
            "the existing memory in place instead of creating duplicates, blocks secrets, and "
            "automatically refreshes ~/.gemini/memory-vault/MEMORIES.md."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "description": (
                        "Memory type: 'preference' (coding/tooling/communication preferences), "
                        "'pitfall' (bugs, root causes, and workarounds), "
                        "'decision' (architecture/design choices), or 'context' (durable background)."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": "Short, scannable headline summarizing the memory (<= 80 chars).",
                },
                "content": {
                    "type": "string",
                    "description": (
                        "Actionable details. For pitfalls include Symptom / Root Cause / Fix. "
                        "For preferences include the concrete rule and any exceptions."
                    ),
                },
                "scope": {
                    "type": "string",
                    "default": "global",
                    "description": (
                        "'global' for cross-project memories, or any path inside a project "
                        "(automatically normalized to its Git repository root)."
                    ),
                },
                "id": {
                    "type": "integer",
                    "description": "Optional existing memory ID to update precisely in place.",
                },
                "key": {
                    "type": "string",
                    "description": (
                        "Optional unique semantic slug for idempotent upsert, e.g. 'pref.pkg_manager' "
                        "or 'pitfall.sqlite_fts5_cjk'."
                    ),
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional lowercase keywords for retrieval, e.g. ['python', 'sqlite', 'macos'].",
                },
                "importance": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 3,
                    "description": (
                        "1-5 priority. 5 = pinned core preference/redline (injected in full at SessionStart), "
                        "4 = high-value preference or frequent pitfall (shown in SessionStart compact index), "
                        "3 = normal (auto-recalled when relevant), 1-2 = low/reference."
                    ),
                },
                "evidence": {
                    "type": "string",
                    "description": (
                        "Optional verification anchor for pitfalls/decisions: triggering command, "
                        "file path, or concrete error signature (e.g. 'cmd: git push | err: -25320')."
                    ),
                },
                "evidence_policy": {
                    "type": "string",
                    "enum": ["warn", "stage", "reject"],
                    "default": "warn",
                    "description": (
                        "How to handle ungrounded pitfalls/decisions lacking evidence anchors: "
                        "'warn' (save and return warning), 'stage' (downgrade to observations pool), "
                        "or 'reject' (refuse write)."
                    ),
                },
                "on_similar": {
                    "type": "string",
                    "enum": ["warn", "merge", "conflict", "ignore"],
                    "default": "warn",
                    "description": (
                        "How to handle high-similarity existing memories when no exact key matches: "
                        "'warn' (save and surface similar candidates), 'merge' (update best match in place), "
                        "'conflict' (abort and return candidates), or 'ignore'."
                    ),
                },
                "protected": {
                    "type": "boolean",
                    "description": (
                        "If true, mark this memory as write-protected (e.g. derived from an authoritative doc/ADR) "
                        "so ordinary conversation updates cannot overwrite or delete it without a new revision."
                    ),
                },
                "source_doc": {
                    "type": "string",
                    "description": "Optional provenance source document path or URI.",
                },
                "revision": {
                    "type": "string",
                    "description": "Optional provenance revision identifier (e.g. git SHA or doc version).",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Optional idempotency key for retry-safe deduplicated writes.",
                },
                "allow_protected_update": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicit override to allow updating a protected memory without a new revision.",
                },
                "supersedes_id": {
                    "type": "integer",
                    "description": "Optional ID of an older memory that this write supersedes (sets valid_until/superseded_by on old row).",
                },
                "supersedes_key": {
                    "type": "string",
                    "description": "Optional semantic key of an older memory that this write supersedes.",
                },
                "valid_until": {
                    "type": "string",
                    "description": "Optional ISO UTC expiry timestamp marking when this memory stopped being valid.",
                },
            },
            "required": ["category", "title", "content"],
        },
    },
    {
        "name": "memory_get",
        "description": (
            "Fetch full details for specific memories by numeric `ids` and/or semantic `keys` "
            "(Layer 2 progressive disclosure after seeing compact index entries)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "List of memory IDs to fetch in full.",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of semantic keys to fetch in full.",
                },
                "include_history": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, also return chronological evolution chains (supersedes/superseded_by) for matched memories.",
                },
            },
        },
    },
    {
        "name": "memory_search",
        "description": (
            "Search cross-conversation memories using FTS5 full-text search with time decay and "
            "hit-count ranking (supports Chinese, English, and mixed technical terms). "
            "Searches both the project's Git root scope and global memories by default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keywords, error snippet, topic, or question to search for.",
                },
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "description": "Optional category filter.",
                },
                "scope": {
                    "type": "string",
                    "description": "Optional project path (auto-normalized to Git root) to prioritize alongside global memories.",
                },
                "include_global": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to include global memories when `scope` is set.",
                },
                "include_superseded": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, include historical superseded/expired memories.",
                },
                "compact": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, return lightweight index entries (id/key/title/category/importance) without full content.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 8,
                    "description": "Maximum number of results to return.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_list",
        "description": "List stored memories sorted by locality, importance, and recency.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "description": "Optional category filter.",
                },
                "scope": {
                    "type": "string",
                    "description": "Optional project path filter (auto-normalized to Git root) or 'global'.",
                },
                "include_global": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include global memories when filtering by workspace scope.",
                },
                "min_importance": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 1,
                },
                "only_auto": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, list only entries tagged 'auto-captured'.",
                },
                "include_archived": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, include archived (cold) memories alongside active ones.",
                },
                "only_archived": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, list only archived (cold) memories.",
                },
                "include_superseded": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, include historical superseded/expired memories.",
                },
                "source_doc": {
                    "type": "string",
                    "description": "Optional exact provenance source_doc filter (reverse provenance lookup).",
                },
                "revision": {
                    "type": "string",
                    "description": "Optional provenance revision filter (used with source_doc).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 30,
                },
            },
        },
    },
    {
        "name": "memory_delete",
        "description": (
            "Delete a memory by numeric `id` or semantic `key`, updating MEMORIES.md automatically. "
            "Set `forget: true` to record a SHA-256 tombstone so background auto-capture never resurrects it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "integer",
                    "description": "Numeric ID of the memory to delete.",
                },
                "key": {
                    "type": "string",
                    "description": "Unique semantic key of the memory to delete.",
                },
                "forget": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, permanently tombstone the content hash so background auto-capture skips it.",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, allow deleting a write-protected memory.",
                },
            },
        },
    },
    {
        "name": "memory_export_markdown",
        "description": (
            "Export memories as human-readable Markdown and optionally write a backup file "
            "(defaults to ~/.gemini/memory-vault/MEMORIES.md)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "Optional project scope filter.",
                },
                "include_global": {
                    "type": "boolean",
                    "default": True,
                },
                "write_file": {
                    "type": "boolean",
                    "default": True,
                    "description": "If true, writes the Markdown file to disk as well as returning it.",
                },
                "output_path": {
                    "type": "string",
                    "description": (
                        "Optional custom output file path when write_file is true "
                        "(must be inside the vault directory or the specified project scope directory)."
                    ),
                },
            },
        },
    },
    {
        "name": "memory_observe",
        "description": (
            "Silently record a tentative/implicit user preference or habit into the cross-conversation "
            "observation pool (zero prompt token cost while observing). Automatically promotes to a "
            "formal preference once corroborated across >= 2 distinct conversations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "facet_key": {
                    "type": "string",
                    "description": (
                        "Stable semantic facet key so paraphrases across conversations converge, "
                        "e.g. 'pref.style.concise', 'pref.code.zero_deps', 'pref.tool.pnpm'."
                    ),
                },
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "default": "preference",
                },
                "title": {"type": "string", "description": "Concise normalized preference headline."},
                "content": {"type": "string", "description": "Normalized description of the observed pattern."},
                "conversation_id": {
                    "type": "string",
                    "description": "Identifier of the current conversation/dialog for cross-session counting.",
                },
                "sample": {"type": "string", "description": "Optional brief excerpt showing how it appeared this session."},
                "scope": {"type": "string", "default": "global"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "promote_threshold": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                "importance": {"type": "integer", "minimum": 1, "maximum": 5, "default": 4},
            },
            "required": ["facet_key", "title", "content", "conversation_id"],
        },
    },
    {
        "name": "memory_observations",
        "description": "List pending observations, manually promote one early, or dismiss+tombstone it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "promote", "dismiss"],
                    "default": "list",
                },
                "id": {"type": "integer", "description": "Observation ID (required for promote/dismiss)."},
                "status": {
                    "type": "string",
                    "enum": ["observing", "promoted", "dismissed", "all"],
                    "default": "observing",
                },
                "forget": {"type": "boolean", "default": True, "description": "Write SHA-256 tombstone on dismiss."},
                "importance": {"type": "integer", "minimum": 1, "maximum": 5, "default": 4},
            },
        },
    },
    {
        "name": "memory_archive",
        "description": (
            "Manage cold/archived memories: list archived items, archive an entry (★5 core redlines are exempt), "
            "restore an archived entry back to active recall, run an auto-archive sweep over stale zero-hit entries, "
            "or permanently purge archived items."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "archive", "restore", "sweep", "purge"],
                    "default": "list",
                },
                "id": {"type": "integer", "description": "Memory ID (for archive/restore/single purge)."},
                "key": {"type": "string", "description": "Semantic key (for archive/restore)."},
                "auto_days": {"type": "integer", "minimum": 1, "default": 30, "description": "Days before zero-hit auto-captured entries archive."},
                "low_importance_days": {"type": "integer", "minimum": 1, "default": 60, "description": "Days before zero-hit ★1-2 entries archive."},
                "mid_importance_days": {"type": "integer", "minimum": 1, "default": 90, "description": "Days before zero-hit ★3 entries archive."},
                "dry_run": {"type": "boolean", "default": False, "description": "Preview sweep candidates without mutating DB."},
                "older_than_days": {"type": "integer", "minimum": 0, "description": "For purge: only delete items archived at least N days ago."},
                "forget": {"type": "boolean", "default": False, "description": "For purge: write SHA-256 tombstones."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
    },
    {
        "name": "memory_stats",
        "description": (
            "Return memory vault statistics (active count, archived count, auto-captured count, "
            "tombstone count, breakdown, paths). Set `anonymized_report: true` to export a "
            "privacy-safe daily runtime summary with zero titles, contents, keys, or file paths."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "anonymized_report": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, return strictly anonymized runtime metrics suitable for sharing.",
                },
            },
        },
    },
]


def _write_message(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(req_id: Any, result: Dict[str, Any]) -> None:
    _write_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id: Any, code: int, message: str) -> None:
    _write_message({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _tool_text(text: str, is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def _tool_memory_save(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    on_similar = (args.get("on_similar") or "warn").strip().lower()
    store_sim_mode = "ignore" if on_similar == "warn" else on_similar
    record, action = store.save(
        category=args["category"],
        title=args["title"],
        content=args["content"],
        scope=args.get("scope", "global"),
        key=args.get("key"),
        memory_id=int(args["id"]) if args.get("id") is not None else None,
        tags=args.get("tags"),
        importance=args.get("importance", 3),
        evidence=args.get("evidence"),
        respect_tombstones=False,
        evidence_policy=args.get("evidence_policy", "warn"),
        on_similar=store_sim_mode,
        protected=args.get("protected"),
        source_doc=args.get("source_doc"),
        revision=args.get("revision"),
        idempotency_key=args.get("idempotency_key"),
        allow_protected_update=bool(args.get("allow_protected_update", False)),
        supersedes_id=int(args["supersedes_id"]) if args.get("supersedes_id") is not None else None,
        supersedes_key=args.get("supersedes_key"),
        valid_until=args.get("valid_until"),
    )
    payload: Dict[str, Any] = {"action": action, "memory": record}
    if action in ("created", "updated", "merged") and isinstance(record, dict) and "id" in record:
        ev_check = assess_evidence(
            record["category"], record["title"], record["content"], record.get("evidence", "")
        )
        if not ev_check["grounded"]:
            payload["evidence_warning"] = ev_check["reason"]
        if action == "created" and on_similar == "warn":
            similar = store.find_similar(
                title=record["title"],
                content=record["content"],
                category=record["category"],
                scope=record["scope"],
                include_global=True,
                threshold=0.58,
                exclude_id=int(record["id"]),
                limit=3,
            )
            if similar:
                payload["similar_memories"] = [
                    {
                        "id": m["id"],
                        "key": m["key"],
                        "title": m["title"],
                        "scope": m["scope"],
                        "importance": m["importance"],
                        "similarity": m["similarity"],
                    }
                    for m in similar
                ]
    return _tool_text(json.dumps(payload, ensure_ascii=False, indent=2))


def _tool_memory_get(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    items = store.get_many(
        ids=args.get("ids"),
        keys=args.get("keys"),
        record_hits=True,
    )
    resp: Dict[str, Any] = {"count": len(items), "memories": items}
    if args.get("include_history"):
        chains: Dict[str, List[Dict[str, Any]]] = {}
        for m in items:
            label = m.get("key") or str(m["id"])
            chains[label] = store.get_evolution_chain(memory_id=int(m["id"]))
        resp["evolution_chains"] = chains
    return _tool_text(json.dumps(resp, ensure_ascii=False, indent=2))


def _tool_memory_search(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    scopes = [args["scope"]] if args.get("scope") else None
    results = store.search(
        query=args["query"],
        category=args.get("category"),
        scopes=scopes,
        include_global=bool(args.get("include_global", True)),
        include_superseded=bool(args.get("include_superseded", False)),
        limit=int(args.get("limit", 8)),
        drop_stopwords=False,
        record_hits=True,
    )
    if args.get("compact"):
        compact_rows = [
            {
                "id": m["id"],
                "key": m["key"],
                "category": m["category"],
                "scope": m["scope"],
                "importance": m["importance"],
                "title": m["title"],
                "tags": m["tags"],
            }
            for m in results
        ]
        return _tool_text(json.dumps({"count": len(compact_rows), "memories": compact_rows}, ensure_ascii=False, indent=2))
    return _tool_text(json.dumps({"count": len(results), "memories": results}, ensure_ascii=False, indent=2))


def _tool_memory_list(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    if args.get("source_doc"):
        results = store.query_by_source(
            source_doc=args["source_doc"],
            revision=args.get("revision"),
            include_archived=bool(args.get("include_archived", False)),
            limit=int(args.get("limit", 30)),
        )
        return _tool_text(json.dumps({"count": len(results), "memories": results}, ensure_ascii=False, indent=2))
    scopes = [args["scope"]] if args.get("scope") else None
    results = store.list_memories(
        category=args.get("category"),
        scopes=scopes,
        include_global=bool(args.get("include_global", True)),
        min_importance=int(args.get("min_importance", 1)),
        only_auto=bool(args.get("only_auto", False)),
        include_archived=bool(args.get("include_archived", False)),
        only_archived=bool(args.get("only_archived", False)),
        include_superseded=bool(args.get("include_superseded", False)),
        limit=int(args.get("limit", 30)),
    )
    return _tool_text(json.dumps({"count": len(results), "memories": results}, ensure_ascii=False, indent=2))


def _tool_memory_delete(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    deleted = store.delete(
        memory_id=args.get("id"),
        key=args.get("key"),
        forget=bool(args.get("forget", False)),
        force=bool(args.get("force", False)),
    )
    if deleted is None:
        return _tool_text(json.dumps({"deleted": False, "message": "Memory not found"}, ensure_ascii=False))
    return _tool_text(json.dumps({"deleted": True, "memory": deleted}, ensure_ascii=False, indent=2))


def _tool_memory_export_markdown(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    scopes = [args["scope"]] if args.get("scope") else None
    out_path: Optional[Path] = None
    if args.get("write_file", True):
        custom = args.get("output_path")
        if custom:
            out_path = Path(custom)
        elif not scopes:
            out_path = store.mirror_path
        # A scope-filtered export must never overwrite the full MEMORIES.md mirror;
        # without an explicit output_path it is returned inline only.
    md, saved = store.export_markdown(
        scopes=scopes,
        include_global=bool(args.get("include_global", True)),
        output_path=out_path,
        enforce_path_whitelist=True,
    )
    header = f"Exported to: {saved}\n\n" if saved else ""
    return _tool_text(header + md)


def _tool_memory_observe(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    res = store.observe(
        facet_key=args["facet_key"],
        category=args.get("category", "preference"),
        title=args["title"],
        content=args["content"],
        scope=args.get("scope", "global"),
        conversation_id=args["conversation_id"],
        sample=args.get("sample"),
        tags=args.get("tags"),
        promote_threshold=int(args.get("promote_threshold", 2)),
        importance=int(args.get("importance", 4)),
    )
    return _tool_text(json.dumps(res, ensure_ascii=False, indent=2))


def _tool_memory_observations(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    act = (args.get("action") or "list").strip().lower()
    if act == "list":
        rows = store.list_observations(status=args.get("status", "observing"), limit=50)
        return _tool_text(json.dumps({"count": len(rows), "observations": rows}, ensure_ascii=False, indent=2))
    if act == "promote":
        res = store.promote_observation(obs_id=int(args["id"]), importance=int(args.get("importance", 4)))
        if res is None:
            return _tool_text(json.dumps({"ok": False, "message": "Observation not found"}))
        return _tool_text(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
    if act == "dismiss":
        res = store.dismiss_observation(obs_id=int(args["id"]), forget=bool(args.get("forget", True)))
        if res is None:
            return _tool_text(json.dumps({"ok": False, "message": "Observation not found"}))
        return _tool_text(json.dumps({"ok": True, "observation": res}, ensure_ascii=False, indent=2))
    return _tool_text(f"Unknown action: {act}", is_error=True)


def _tool_memory_archive(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    act = (args.get("action") or "list").strip().lower()
    if act == "list":
        rows = store.list_memories(only_archived=True, limit=int(args.get("limit", 50)))
        return _tool_text(json.dumps({"count": len(rows), "memories": rows}, ensure_ascii=False, indent=2))
    if act == "archive":
        res = store.archive(memory_id=args.get("id"), key=args.get("key"))
        if res is None:
            return _tool_text(json.dumps({"ok": False, "message": "Memory not found"}))
        return _tool_text(json.dumps({"ok": True, "memory": res}, ensure_ascii=False, indent=2))
    if act == "restore":
        res = store.unarchive(memory_id=args.get("id"), key=args.get("key"))
        if res is None:
            return _tool_text(json.dumps({"ok": False, "message": "Memory not found"}))
        return _tool_text(json.dumps({"ok": True, "memory": res}, ensure_ascii=False, indent=2))
    if act == "sweep":
        res = store.auto_archive_stale(
            auto_days=int(args.get("auto_days", 30)),
            low_importance_days=int(args.get("low_importance_days", 60)),
            mid_importance_days=args.get("mid_importance_days", 90),
            dry_run=bool(args.get("dry_run", False)),
        )
        return _tool_text(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
    if act == "purge":
        res = store.purge_archived(
            memory_id=args.get("id"),
            older_than_days=args.get("older_than_days"),
            forget=bool(args.get("forget", False)),
        )
        return _tool_text(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
    return _tool_text(f"Unknown action: {act}", is_error=True)


def _tool_memory_stats(store: MemoryStore, args: Dict[str, Any]) -> Dict[str, Any]:
    if args.get("anonymized_report"):
        return _tool_text(json.dumps(store.runtime_report(), ensure_ascii=False, indent=2))
    return _tool_text(json.dumps(store.stats(), ensure_ascii=False, indent=2))


_TOOL_HANDLERS: Dict[str, Callable[[MemoryStore, Dict[str, Any]], Dict[str, Any]]] = {
    "memory_save": _tool_memory_save,
    "memory_get": _tool_memory_get,
    "memory_search": _tool_memory_search,
    "memory_list": _tool_memory_list,
    "memory_delete": _tool_memory_delete,
    "memory_export_markdown": _tool_memory_export_markdown,
    "memory_observe": _tool_memory_observe,
    "memory_observations": _tool_memory_observations,
    "memory_archive": _tool_memory_archive,
    "memory_stats": _tool_memory_stats,
}


def _handle_tool_call(store: MemoryStore, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return _tool_text(f"Unknown tool: {name}", is_error=True)
    return handler(store, args)


def _handle_resource_read(store: MemoryStore, uri: str) -> Dict[str, Any]:
    clean_uri = (uri or "").strip()
    if clean_uri == "memory://index":
        rows = store.list_memories(limit=None)
        lines = ["# Memory Vault Index", ""]
        for m in rows:
            scope_tag = "global" if m["scope"] == "global" else Path(m["scope"]).name
            lines.append(f"- #{m['id']} [{m['category']}/★{m['importance']}] {m['title']} ({scope_tag})")
        return {"contents": [{"uri": clean_uri, "mimeType": "text/markdown", "text": "\n".join(lines) + "\n"}]}

    if clean_uri == "memory://mirror":
        md, _ = store.export_markdown(output_path=None)
        return {"contents": [{"uri": clean_uri, "mimeType": "text/markdown", "text": md}]}

    if clean_uri == "memory://stats":
        return {
            "contents": [
                {
                    "uri": clean_uri,
                    "mimeType": "application/json",
                    "text": json.dumps(store.stats(), ensure_ascii=False, indent=2),
                }
            ]
        }

    if clean_uri.startswith("memory://item/"):
        raw_target = unquote(clean_uri[len("memory://item/"):]).strip()
        if not raw_target:
            raise LookupError(f"Resource not found: {clean_uri}")
        if raw_target.isdigit():
            items = store.get_many(ids=[int(raw_target)], record_hits=True, hit_kind="use")
        else:
            items = store.get_many(keys=[raw_target], record_hits=True, hit_kind="use")
        if not items:
            raise LookupError(f"Memory item not found: {raw_target}")
        item = items[0]
        item["evolution_chain"] = store.get_evolution_chain(memory_id=int(item["id"]))
        return {
            "contents": [
                {
                    "uri": clean_uri,
                    "mimeType": "application/json",
                    "text": json.dumps(item, ensure_ascii=False, indent=2),
                }
            ]
        }

    if clean_uri.startswith("memory://scope/"):
        raw_scope = unquote(clean_uri[len("memory://scope/"):]).strip()
        if not raw_scope:
            raise LookupError(f"Resource not found: {clean_uri}")
        all_rows = store.list_memories(limit=None)
        if raw_scope.lower() == "global":
            matched = [m for m in all_rows if m["scope"] == "global"]
        else:
            matched = [
                m for m in all_rows
                if m["scope"] == raw_scope or (m["scope"] != "global" and Path(m["scope"]).name == raw_scope)
            ]
        md = render_markdown(matched, db_path=store.db_path)
        return {"contents": [{"uri": clean_uri, "mimeType": "text/markdown", "text": md}]}

    raise LookupError(f"Resource not found: {clean_uri}")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="memory-vault-mcp",
        description="Run the Memory Vault zero-dependency stdio MCP server.",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite memories.db (defaults to MEMORY_VAULT_DB or ~/.gemini/memory-vault/memories.db).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {SERVER_VERSION}",
    )
    args = parser.parse_args(argv)
    store = MemoryStore(db_path=Path(args.db) if args.db else None)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            log_event(
                "invalid_json_rpc",
                component="mcp_server",
                level=logging.WARNING,
                db_path=store.db_path,
                error=str(exc),
            )
            continue

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        try:
            if method == "initialize":
                client_version = params.get("protocolVersion")
                version = client_version if client_version in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
                _result(
                    req_id,
                    {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                )
            elif method == "ping":
                _result(req_id, {})
            elif method == "tools/list":
                _result(req_id, {"tools": TOOLS})
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                try:
                    res = _handle_tool_call(store, tool_name, tool_args)
                except Exception as exc:  # noqa: BLE001
                    res = _tool_text(f"Tool error ({tool_name}): {exc}", is_error=True)
                _result(req_id, res)
            elif method == "resources/list":
                _result(req_id, {"resources": RESOURCES})
            elif method == "resources/templates/list":
                _result(req_id, {"resourceTemplates": RESOURCE_TEMPLATES})
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                try:
                    res = _handle_resource_read(store, uri)
                    _result(req_id, res)
                except LookupError as exc:
                    _error(req_id, -32002, str(exc))
            else:
                _error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # noqa: BLE001
            log_event(
                "unhandled_rpc_error",
                component="mcp_server",
                level=logging.ERROR,
                db_path=store.db_path,
                exc_info=True,
                method=method,
                error=str(exc),
            )
            _error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
