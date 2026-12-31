#!/usr/bin/env python3
from __future__ import annotations

import base64
import json
import logging
import subprocess
import sys
from pathlib import Path


def _find_root() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent, here.parent.parent.parent):
        if (cand / "memory_vault").is_dir():
            return cand
    return here.parent


HOOK_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = _find_root()
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from memory_vault.logger import log_event  # noqa: E402


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        print("{}")
        return

    try:
        # Avoid re-running during Stop-hook continuations or canceled turns.
        if payload.get("continuationActive"):
            print("{}")
            return
        if payload.get("terminationReason") in {"USER_CANCELED", "TERMINAL_CUSTOM_HOOK"}:
            print("{}")
            return

        transcript_path = (payload.get("transcriptPath") or "").strip()
        if not transcript_path:
            print("{}")
            return

        worker_payload = {
            "conversationId": payload.get("conversationId") or "default",
            "transcriptPath": transcript_path,
            "workspacePaths": payload.get("workspacePaths") or [],
            "cwd": payload.get("cwd") or "",
        }
        encoded = base64.urlsafe_b64encode(
            json.dumps(worker_payload, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")

        worker = HOOK_DIR / "bg_collect.py"
        # Fire-and-forget detached process so Stop hook never adds user-visible latency.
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
            "stop_collector_failed",
            component="stop_collector",
            level=logging.ERROR,
            exc_info=True,
            error=str(exc),
        )

    print("{}")


if __name__ == "__main__":
    main()
