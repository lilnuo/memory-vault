#!/usr/bin/env python3
"""Loopback Sidecar HTTP server and zero-dependency Web UI for Memory Vault.

Static assets live in `memory_vault/static/` (`index.html`, `style.css`, `app.js`) — zero frontend build.
Security invariants:
- Binds strictly to 127.0.0.1.
- Rejects non-loopback Host headers (DNS-rebinding guard).
- Enforces timing-safe token auth on /api/* when configured.
- Requires Content-Type: application/json (or custom token header) on mutations (CSRF guard).
- Distinguishes 400 client validation errors from 500 internal errors (logged as JSONL).
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import logging
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Sequence
from urllib.parse import parse_qs, unquote, urlparse

from memory_vault import __version__
from memory_vault.logger import log_event
from memory_vault.store import MemoryStore, VALID_CATEGORIES

VERSION = os.environ.get("MEMORY_VAULT_VERSION", __version__)
MAX_BODY_BYTES = 256 * 1024
ALLOWED_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]"}
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _find_preload_js() -> str:
    candidates = []
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        candidates.append(Path(app_data) / "lib" / "node_modules" / "sidecar_sdk" / "preload.js")
    candidates.append(Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "preload.js")
    for p in candidates:
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except OSError:
                pass
    return ""


def _load_static_bytes(static_dir: Path, filename: str) -> bytes:
    return (static_dir / filename).read_bytes()


def _render_index_html(static_dir: Path, token: str) -> bytes:
    raw = (static_dir / "index.html").read_text(encoding="utf-8")
    rendered = raw.replace("{{TOKEN}}", html.escape(token or "", quote=True)).replace(
        "{{VERSION}}", html.escape(VERSION, quote=True)
    )
    return rendered.encode("utf-8")


def create_server(
    port: int = 0,
    token: str = "",
    db_path: Optional[Path] = None,
    static_dir: Optional[Path] = None,
) -> ThreadingHTTPServer:
    store = MemoryStore(db_path=db_path)
    assets_dir = Path(static_dir).resolve() if static_dir is not None else STATIC_DIR
    preload_js = _find_preload_js().encode("utf-8")
    html_bytes = _render_index_html(assets_dir, token)
    css_bytes = _load_static_bytes(assets_dir, "style.css")
    js_bytes = _load_static_bytes(assets_dir, "app.js")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length > MAX_BODY_BYTES:
                raise ValueError("Payload too large")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _is_authorized(self, parsed_url: Any) -> bool:
            if not token:
                return True
            if parsed_url.path in ("/", "/preload.js", "/healthz", "/static/style.css", "/static/app.js"):
                return True
            provided = (self.headers.get("x-sidecar-token") or "").strip()
            if not provided:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    provided = auth[7:].strip()
            if not provided:
                qs = parse_qs(parsed_url.query)
                provided = (qs.get("token") or [""])[0].strip()
            return hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8"))

        def _host_allowed(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host:
                return True
            if host.startswith("["):
                hostname = host[: host.find("]") + 1]
            else:
                hostname = host.rsplit(":", 1)[0] if ":" in host else host
            return hostname in ALLOWED_HOSTNAMES

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._host_allowed():
                self._send_json(403, {"error": "Forbidden host"})
                return

            if not self._is_authorized(parsed):
                self._send_json(401, {"error": "Unauthorized"})
                return

            if method in ("POST", "PUT", "DELETE"):
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json" and not self.headers.get("x-sidecar-token"):
                    self._send_json(415, {"error": "Mutations require Content-Type: application/json"})
                    return

            try:
                if method == "GET" and path == "/healthz":
                    self._send_json(200, {"ok": True, "version": VERSION})
                    return

                if method == "GET" and path == "/preload.js":
                    self._send_bytes(200, "application/javascript; charset=utf-8", preload_js)
                    return

                if method == "GET" and path == "/":
                    self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
                    return

                if method == "GET" and path == "/static/style.css":
                    self._send_bytes(200, "text/css; charset=utf-8", css_bytes)
                    return

                if method == "GET" and path == "/static/app.js":
                    self._send_bytes(200, "application/javascript; charset=utf-8", js_bytes)
                    return

                if method == "GET" and path == "/api/overview":
                    self._send_json(200, store.stats())
                    return

                if method == "GET" and path == "/api/observations":
                    self._send_json(200, {"observations": store.list_observations(status="observing", limit=100)})
                    return

                if method == "POST" and path.startswith("/api/observations/") and path.endswith("/promote"):
                    oid = int(path[len("/api/observations/"):-len("/promote")])
                    res = store.promote_observation(obs_id=oid, importance=4)
                    if res is None:
                        self._send_json(404, {"error": "Observation not found"})
                        return
                    self._send_json(200, res)
                    return

                if method == "POST" and path.startswith("/api/observations/") and path.endswith("/dismiss"):
                    oid = int(path[len("/api/observations/"):-len("/dismiss")])
                    res = store.dismiss_observation(obs_id=oid, forget=True)
                    if res is None:
                        self._send_json(404, {"error": "Observation not found"})
                        return
                    self._send_json(200, {"observation": res})
                    return

                if method == "GET" and path == "/api/mirror":
                    md, _ = store.export_markdown(output_path=None)
                    self._send_json(200, {"markdown": md, "mirror_path": str(store.mirror_path)})
                    return

                if method == "GET" and path == "/api/tombstones":
                    self._send_json(200, {"tombstones": store.list_tombstones(limit=200)})
                    return

                if method == "DELETE" and path.startswith("/api/tombstones/"):
                    h = unquote(path[len("/api/tombstones/"):])
                    removed = store.remove_tombstone(h)
                    self._send_json(200, {"removed": removed})
                    return

                if method == "GET" and path == "/api/memories":
                    q = (qs.get("q") or [""])[0].strip()
                    category = (qs.get("category") or [""])[0].strip() or None
                    scope = (qs.get("scope") or [""])[0].strip() or None
                    only_auto = (qs.get("only_auto") or ["0"])[0] == "1"
                    scopes = [scope] if scope else None
                    include_global = False if (scope and scope != "global") else True
                    if q:
                        rows = store.search(
                            q,
                            category=category,
                            scopes=scopes,
                            include_global=include_global,
                            limit=50,
                            record_hits=False,
                        )
                        if only_auto:
                            rows = [r for r in rows if "auto-captured" in (r.get("tags") or [])]
                    else:
                        rows = store.list_memories(
                            category=category,
                            scopes=scopes,
                            include_global=include_global,
                            only_auto=only_auto,
                            limit=100,
                        )
                    self._send_json(200, {"memories": rows})
                    return

                if method == "GET" and path == "/api/archived":
                    self._send_json(200, {"memories": store.list_memories(only_archived=True, limit=200)})
                    return

                if method == "POST" and path == "/api/archive/sweep":
                    body = self._read_json()
                    res = store.auto_archive_stale(
                        auto_days=int(body.get("auto_days", 30)),
                        low_importance_days=int(body.get("low_importance_days", 60)),
                        mid_importance_days=body.get("mid_importance_days", 90),
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(200, res)
                    return

                if method == "POST" and path == "/api/archive/purge":
                    body = self._read_json()
                    res = store.purge_archived(
                        memory_id=body.get("id"),
                        older_than_days=body.get("older_than_days"),
                        forget=bool(body.get("forget", False)),
                    )
                    self._send_json(200, res)
                    return

                if method == "POST" and path == "/api/memories":
                    body = self._read_json()
                    cat = body.get("category") or "preference"
                    if cat not in VALID_CATEGORIES:
                        self._send_json(400, {"error": f"Invalid category: {cat}"})
                        return
                    raw_id = body.get("id")
                    memory_id = int(raw_id) if raw_id is not None and str(raw_id).strip() != "" else None
                    rec, action = store.save(
                        category=cat,
                        title=str(body.get("title") or ""),
                        content=str(body.get("content") or ""),
                        scope=str(body.get("scope") or "global"),
                        key=body.get("key") or None,
                        memory_id=memory_id,
                        tags=body.get("tags"),
                        importance=int(body.get("importance") or 4),
                        evidence=body.get("evidence"),
                        evidence_policy=str(body.get("evidence_policy") or "warn"),
                        on_similar=str(body.get("on_similar") or "ignore"),
                        respect_tombstones=False,
                    )
                    self._send_json(200, {"action": action, "memory": rec})
                    return

                if method == "PUT" and path.startswith("/api/memories/"):
                    mid_str = path[len("/api/memories/"):]
                    body = self._read_json()
                    cat = body.get("category") or "preference"
                    if cat not in VALID_CATEGORIES:
                        self._send_json(400, {"error": f"Invalid category: {cat}"})
                        return
                    rec, action = store.save(
                        category=cat,
                        title=str(body.get("title") or ""),
                        content=str(body.get("content") or ""),
                        scope=str(body.get("scope") or "global"),
                        key=body.get("key") or None,
                        memory_id=int(mid_str),
                        tags=body.get("tags"),
                        importance=int(body.get("importance") or 4),
                        evidence=body.get("evidence"),
                        evidence_policy=str(body.get("evidence_policy") or "warn"),
                        on_similar=str(body.get("on_similar") or "ignore"),
                        respect_tombstones=False,
                    )
                    self._send_json(200, {"action": action, "memory": rec})
                    return

                if method == "POST" and path.startswith("/api/memories/") and path.endswith("/promote"):
                    mid_str = path[len("/api/memories/"):-len("/promote")]
                    promoted = store.promote(memory_id=int(mid_str), importance=4)
                    if promoted is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"memory": promoted})
                    return

                if method == "POST" and path.startswith("/api/memories/") and path.endswith("/archive"):
                    mid_str = path[len("/api/memories/"):-len("/archive")]
                    archived = store.archive(memory_id=int(mid_str))
                    if archived is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"memory": archived})
                    return

                if method == "POST" and path.startswith("/api/memories/") and path.endswith("/unarchive"):
                    mid_str = path[len("/api/memories/"):-len("/unarchive")]
                    restored = store.unarchive(memory_id=int(mid_str))
                    if restored is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"memory": restored})
                    return

                if method == "DELETE" and path.startswith("/api/memories/"):
                    mid_str = path[len("/api/memories/"):]
                    forget = (qs.get("forget") or ["0"])[0] == "1"
                    deleted = store.delete(memory_id=int(mid_str), forget=forget)
                    if deleted is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"deleted": True, "memory": deleted})
                    return

                self._send_json(404, {"error": "Not found"})
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "http_internal_error",
                    component="sidecar",
                    level=logging.ERROR,
                    db_path=store.db_path,
                    exc_info=True,
                    method=method,
                    path=path,
                    error=str(exc),
                )
                self._send_json(500, {"error": "Internal server error"})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.store = store  # type: ignore[attr-defined]
    return httpd


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="memory-vault-ui",
        description="Run the Memory Vault loopback Web UI (zero third-party dependencies).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Loopback TCP port (defaults to ANTIGRAVITY_SIDECAR_WEB_PORT / SIDECAR_PORT / PORT / 0).",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite memories.db (defaults to MEMORY_VAULT_DB or ~/.gemini/memory-vault/memories.db).",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Optional auth token (defaults to ANTIGRAVITY_SIDECAR_UI_TOKEN / SIDECAR_TOKEN).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )
    args = parser.parse_args(argv)

    port = (
        args.port
        if args.port is not None
        else int(
            os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
            or os.environ.get("SIDECAR_PORT")
            or os.environ.get("PORT")
            or "0"
        )
    )
    token = (
        args.token
        if args.token is not None
        else (os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN") or os.environ.get("SIDECAR_TOKEN") or "")
    )
    db_path = Path(args.db) if args.db else None
    server = create_server(port=port, token=token, db_path=db_path)
    actual_port = server.server_address[1]
    sys.stdout.write(f"Memory Vault sidecar listening on http://127.0.0.1:{actual_port}\n")
    sys.stdout.flush()

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
