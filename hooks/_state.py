from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Set


def _state_file(payload: Dict[str, Any]) -> Path:
    conv_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(payload.get("conversationId") or "default"))
    artifact_dir = (payload.get("artifactDirectoryPath") or "").strip()
    if artifact_dir:
        base = Path(artifact_dir).expanduser() / "scratch"
        base.mkdir(parents=True, exist_ok=True)
        return base / ".memory_vault_hook_state.json"
    base = Path(tempfile.gettempdir()) / "memory-vault-state"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{conv_id}.json"


def load_hook_state(payload: Dict[str, Any]) -> Dict[str, Any]:
    path = _state_file(payload)
    if not path.exists():
        return {"injectedIds": [], "lastInitialNumSteps": -1}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"injectedIds": [], "lastInitialNumSteps": -1}
        ids = [int(x) for x in data.get("injectedIds", []) if isinstance(x, (int, str)) and str(x).isdigit()]
        last_steps = int(data.get("lastInitialNumSteps", -1))
        return {"injectedIds": ids, "lastInitialNumSteps": last_steps}
    except Exception:  # noqa: BLE001
        return {"injectedIds": [], "lastInitialNumSteps": -1}


def save_hook_state(payload: Dict[str, Any], *, injected_ids: Set[int], last_initial_num_steps: int) -> None:
    path = _state_file(payload)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "injectedIds": sorted(int(x) for x in injected_ids),
                    "lastInitialNumSteps": int(last_initial_num_steps),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(str(tmp), str(path))
    except Exception:  # noqa: BLE001
        pass


def extract_scopes(payload: Dict[str, Any]) -> List[str]:
    scopes: List[str] = []
    for p in payload.get("workspacePaths") or []:
        if isinstance(p, str) and p.strip():
            scopes.append(p.strip())
    cwd = (payload.get("cwd") or "").strip()
    if cwd and cwd not in scopes:
        scopes.append(cwd)
    return scopes
