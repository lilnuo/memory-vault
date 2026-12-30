#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

from lib.store import MemoryStore, VALID_CATEGORIES  # noqa: E402

SERVER_NAME = "memory-vault"
SERVER_VERSION = "1.3.1"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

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
                    "description": "Optional custom output file path when write_file is true.",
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
        "name": "memory_stats",
        "description": "Return memory vault statistics (total count, auto-captured count, tombstone count, breakdown, paths).",
        "inputSchema": {
            "type": "object",
            "properties": {},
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


def _handle_tool_call(store: MemoryStore, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "memory_save":
        record, action = store.save(
            category=args["category"],
            title=args["title"],
            content=args["content"],
            scope=args.get("scope", "global"),
            key=args.get("key"),
            tags=args.get("tags"),
            importance=args.get("importance", 3),
            respect_tombstones=False,
        )
        return _tool_text(json.dumps({"action": action, "memory": record}, ensure_ascii=False, indent=2))

    if name == "memory_get":
        items = store.get_many(
            ids=args.get("ids"),
            keys=args.get("keys"),
            record_hits=True,
        )
        return _tool_text(json.dumps({"count": len(items), "memories": items}, ensure_ascii=False, indent=2))

    if name == "memory_search":
        scopes = [args["scope"]] if args.get("scope") else None
        results = store.search(
            query=args["query"],
            category=args.get("category"),
            scopes=scopes,
            include_global=bool(args.get("include_global", True)),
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

    if name == "memory_list":
        scopes = [args["scope"]] if args.get("scope") else None
        results = store.list_memories(
            category=args.get("category"),
            scopes=scopes,
            include_global=bool(args.get("include_global", True)),
            min_importance=int(args.get("min_importance", 1)),
            only_auto=bool(args.get("only_auto", False)),
            limit=int(args.get("limit", 30)),
        )
        return _tool_text(json.dumps({"count": len(results), "memories": results}, ensure_ascii=False, indent=2))

    if name == "memory_delete":
        deleted = store.delete(
            memory_id=args.get("id"),
            key=args.get("key"),
            forget=bool(args.get("forget", False)),
        )
        if deleted is None:
            return _tool_text(json.dumps({"deleted": False, "message": "Memory not found"}, ensure_ascii=False))
        return _tool_text(json.dumps({"deleted": True, "memory": deleted}, ensure_ascii=False, indent=2))

    if name == "memory_export_markdown":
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
        )
        header = f"Exported to: {saved}\n\n" if saved else ""
        return _tool_text(header + md)

    if name == "memory_observe":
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

    if name == "memory_observations":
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

    if name == "memory_stats":
        return _tool_text(json.dumps(store.stats(), ensure_ascii=False, indent=2))

    return _tool_text(f"Unknown tool: {name}", is_error=True)


def main() -> None:
    store = MemoryStore()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[memory-vault] Invalid JSON: {exc}\n")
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
                        "capabilities": {"tools": {"listChanged": False}},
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
            else:
                _error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[memory-vault] Unhandled error: {traceback.format_exc()}\n")
            _error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
