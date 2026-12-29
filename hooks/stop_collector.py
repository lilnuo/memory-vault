#!/usr/bin/env python3
from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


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

        worker = PLUGIN_ROOT / "hooks" / "bg_collect.py"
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
        sys.stderr.write(f"[memory-vault Stop] {exc}\n")

    print("{}")


if __name__ == "__main__":
    main()
