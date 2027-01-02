#!/usr/bin/env python3
"""Claude Code Stop hook: spawns a detached background collector with zero turn latency."""
from __future__ import annotations

import base64
import json
import logging
import subprocess
import sys
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))

from _common import ensure_repo_on_path  # noqa: E402

ensure_repo_on_path()
from memory_vault.logger import log_event  # noqa: E402


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return

    try:
        if payload.get("stop_hook_active"):
            print("{}")
            return

        transcript_path = (payload.get("transcript_path") or "").strip()
        if not transcript_path:
            print("{}")
            return

        worker_payload = {
            "session_id": payload.get("session_id") or "default",
            "cwd": payload.get("cwd") or "",
            "transcript_path": transcript_path,
        }
        encoded = base64.urlsafe_b64encode(
            json.dumps(worker_payload, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")

        worker = _HOOK_DIR / "bg_collect_claude.py"
        subprocess.Popen(
            [sys.executable, str(worker), "--payload-b64", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception as exc:  # noqa: BLE001
        log_event(
            "claude_stop_collector_failed",
            component="claude_stop_collector",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )

    print("{}")


if __name__ == "__main__":
    main()
