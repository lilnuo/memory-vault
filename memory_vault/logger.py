"""Structured JSONL logging for Memory Vault using stdlib RotatingFileHandler.

Strictly never writes to stdout so stdio MCP JSON-RPC framing stays 100% pure.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Optional

MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB per file
BACKUP_COUNT = 2


class _JsonlFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname,
            "component": getattr(record, "component", "memory-vault"),
            "event": getattr(record, "event", record.getMessage()),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def default_log_path(db_path: Optional[Path] = None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser().resolve().parent / "memory-vault.log"
    env_db = os.environ.get("MEMORY_VAULT_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser().resolve().parent / "memory-vault.log"
    return (Path.home() / ".gemini" / "memory-vault" / "memory-vault.log").resolve()


def get_logger(
    component: str = "memory-vault",
    *,
    db_path: Optional[Path] = None,
    log_path: Optional[Path] = None,
) -> logging.Logger:
    """Return a JSONL file logger backed by RotatingFileHandler (5 MB x 2 backups)."""
    target = Path(log_path).expanduser().resolve() if log_path is not None else default_log_path(db_path)
    logger_name = f"memory_vault.{target}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not any(isinstance(h, RotatingFileHandler) and Path(h.baseFilename).resolve() == target for h in logger.handlers):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(target),
                maxBytes=MAX_LOG_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setFormatter(_JsonlFormatter())
            logger.addHandler(handler)
        except OSError:
            # Read-only filesystem fallback: attach NullHandler rather than touching stdout.
            if not logger.handlers:
                logger.addHandler(logging.NullHandler())

    return logger


def log_event(
    event: str,
    *,
    component: str = "memory-vault",
    level: int = logging.INFO,
    db_path: Optional[Path] = None,
    log_path: Optional[Path] = None,
    exc_info: bool = False,
    **fields: Any,
) -> None:
    """Emit a structured JSONL event without ever writing to stdout."""
    logger = get_logger(component, db_path=db_path, log_path=log_path)
    logger.log(
        level,
        event,
        exc_info=exc_info,
        extra={"component": component, "event": event, "fields": fields},
    )
