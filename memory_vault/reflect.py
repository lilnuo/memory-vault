"""Optional opt-in async reflect extractor (stdlib urllib only; disabled by default)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from memory_vault.facets import assess_evidence
from memory_vault.tokenizer import VALID_CATEGORIES, contains_secret, normalize_tags

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

_SYSTEM_PROMPT = (
    "You extract durable, reusable engineering memories from a single coding-assistant turn. "
    "Output STRICT JSON only: {\"items\": [{\"category\": \"preference|pitfall|decision|context\", "
    "\"facet_key\": \"optional.slug\", \"title\": \"concise headline\", "
    "\"content\": \"actionable rule or Symptom/RootCause/Fix\", "
    "\"evidence\": \"command, file path, or error signature for pitfall/decision\", "
    "\"confidence\": 0.0, \"tags\": [\"tag\"]}]}. "
    "Return {\"items\": []} if nothing is durable. Never include secrets or one-off requests."
)


@dataclass(frozen=True)
class ReflectConfig:
    provider: str  # "ollama" | "openai_compat"
    model: str
    url: str
    api_key: str = ""
    timeout_sec: float = 12.0
    min_confidence: float = 0.75


def _clamp_float(raw: Optional[str], default: float, lo: float, hi: float) -> float:
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(lo, min(hi, val))


def reflect_config_from_env(env: Optional[Mapping[str, str]] = None) -> Optional[ReflectConfig]:
    """Read opt-in reflect configuration from env vars. Returns `None` when disabled/unset."""
    source = os.environ if env is None else env
    provider = (source.get("MEMORY_VAULT_REFLECT_PROVIDER") or "").strip().lower()
    if provider not in ("ollama", "openai_compat"):
        return None

    timeout_sec = _clamp_float(source.get("MEMORY_VAULT_REFLECT_TIMEOUT"), 12.0, 1.0, 60.0)
    min_conf = _clamp_float(source.get("MEMORY_VAULT_REFLECT_MIN_CONFIDENCE"), 0.75, 0.5, 1.0)

    if provider == "ollama":
        url = (source.get("MEMORY_VAULT_REFLECT_URL") or "http://127.0.0.1:11434/api/chat").strip()
        model = (source.get("MEMORY_VAULT_REFLECT_MODEL") or "qwen2.5:7b").strip()
        return ReflectConfig(
            provider="ollama",
            model=model,
            url=url,
            api_key=(source.get("MEMORY_VAULT_REFLECT_API_KEY") or "").strip(),
            timeout_sec=timeout_sec,
            min_confidence=min_conf,
        )

    url = (source.get("MEMORY_VAULT_REFLECT_URL") or "").strip()
    if not url:
        return None
    model = (source.get("MEMORY_VAULT_REFLECT_MODEL") or "gpt-4o-mini").strip()
    return ReflectConfig(
        provider="openai_compat",
        model=model,
        url=url,
        api_key=(source.get("MEMORY_VAULT_REFLECT_API_KEY") or "").strip(),
        timeout_sec=timeout_sec,
        min_confidence=min_conf,
    )


def _redact_text(text: str) -> str:
    if not text:
        return ""
    if not contains_secret(text):
        return text
    lines = []
    for ln in text.splitlines():
        lines.append("[REDACTED_SECRET]" if contains_secret(ln) else ln)
    redacted = "\n".join(lines)
    return "[REDACTED_SECRET]" if contains_secret(redacted) else redacted


def sanitize_transcript_for_reflect(turn_steps: Sequence[Dict[str, Any]], max_chars: int = 4000) -> str:
    """Build a secret-redacted, size-bounded summary of a single turn."""
    parts: List[str] = []
    for step in turn_steps:
        stype = step.get("type")
        raw = str(step.get("content") or "").strip()
        if stype == "USER_INPUT" and raw:
            m = _USER_REQ_RE.search(raw)
            user_txt = (m.group(1) if m else raw).strip()
            parts.append(f"USER:\n{_redact_text(user_txt[:1200])}")
        elif stype == "GENERIC" and "exit_code" in step:
            code = step.get("exit_code")
            if isinstance(code, int) and code != 0 and raw:
                parts.append(f"TOOL_ERROR (exit={code}):\n{_redact_text(raw[:900])}")
        elif stype == "PLANNER_RESPONSE" and raw:
            parts.append(f"ASSISTANT:\n{_redact_text(raw[:1600])}")
    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        combined = combined[:max_chars].rstrip()
    return combined


def _http_post_json(
    url: str,
    body: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float,
) -> Dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def parse_reflect_response(raw_text: str) -> List[Dict[str, Any]]:
    """Parse structured extraction JSON, stripping optional markdown fences."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return []
    cleaned = _FENCE_RE.sub("", cleaned).strip()
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        return []
    if isinstance(obj, dict):
        items = obj.get("items")
        if isinstance(items, list):
            return [it for it in items if isinstance(it, dict)]
        return []
    if isinstance(obj, list):
        return [it for it in obj if isinstance(it, dict)]
    return []


def _extract_assistant_text(provider: str, response_json: Dict[str, Any]) -> str:
    if provider == "ollama":
        msg = response_json.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            return msg["content"]
        if isinstance(response_json.get("response"), str):
            return response_json["response"]
        return ""
    choices = response_json.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
    return ""


def reflect_turn(
    turn_steps: Sequence[Dict[str, Any]],
    config: ReflectConfig,
    *,
    transport_fn: Optional[Callable[[ReflectConfig, List[Dict[str, str]]], str]] = None,
) -> List[Dict[str, Any]]:
    """Run opt-in LLM reflection on one sanitized turn and return candidate dicts."""
    digest = sanitize_transcript_for_reflect(turn_steps)
    if len(digest) < 20:
        return []

    messages: List[Dict[str, str]] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": digest},
    ]

    if transport_fn is not None:
        raw_reply = transport_fn(config, messages)
        return parse_reflect_response(raw_reply)

    headers: Dict[str, str] = {}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    if config.provider == "ollama":
        body: Dict[str, Any] = {
            "model": config.model,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.0},
        }
    else:
        body = {
            "model": config.model,
            "messages": messages,
            "temperature": 0.0,
        }

    resp_json = _http_post_json(config.url, body, headers, config.timeout_sec)
    raw_reply = _extract_assistant_text(config.provider, resp_json)
    return parse_reflect_response(raw_reply)


def apply_reflected_items(
    store: Any,
    items: Sequence[Dict[str, Any]],
    *,
    scope: str,
    conversation_id: str,
    min_confidence: float = 0.75,
) -> Dict[str, int]:
    """Validate and persist reflected items with strict secret, tombstone, confidence, and evidence gates."""
    counts = {"observed": 0, "promoted": 0, "saved": 0, "rejected": 0}
    for raw in items:
        if not isinstance(raw, dict):
            counts["rejected"] += 1
            continue
        cat = str(raw.get("category") or "").strip().lower()
        title = str(raw.get("title") or "").strip()
        content = str(raw.get("content") or "").strip()
        evidence = str(raw.get("evidence") or "").strip()[:500]
        if cat not in VALID_CATEGORIES or not title or not content:
            counts["rejected"] += 1
            continue
        try:
            confidence = float(raw.get("confidence", 0.0))
        except (TypeError, ValueError):
            counts["rejected"] += 1
            continue
        if confidence < min_confidence:
            counts["rejected"] += 1
            continue

        if contains_secret(f"{title}\n{content}\n{evidence}"):
            counts["rejected"] += 1
            continue
        if store.is_tombstoned(content, title):
            counts["rejected"] += 1
            continue

        raw_tags = raw.get("tags")
        tag_list = list(raw_tags) if isinstance(raw_tags, list) else []
        tag_list.append("auto-reflected")
        tags = [t for t in normalize_tags(tag_list).split(",") if t]

        if cat == "preference":
            fk = str(raw.get("facet_key") or "").strip().lower()
            if not fk:
                h = hashlib.sha1(f"{title}:{content}".lower().encode("utf-8")).hexdigest()[:10]
                fk = f"pref.reflected.{h}"
            res = store.observe(
                facet_key=fk,
                category="preference",
                title=title,
                content=content,
                scope="global",
                conversation_id=conversation_id,
                sample=content[:140],
                tags=tags,
                promote_threshold=2,
                importance=4,
            )
            act = res.get("action")
            if act == "promoted":
                counts["promoted"] += 1
            elif act == "observing":
                counts["observed"] += 1
            else:
                counts["rejected"] += 1
        elif cat in ("pitfall", "decision"):
            if not assess_evidence(cat, title, content, evidence)["grounded"]:
                counts["rejected"] += 1
                continue
            _, action = store.save(
                category=cat,
                title=title,
                content=content,
                evidence=evidence,
                scope=scope,
                tags=tags,
                importance=2,
                respect_tombstones=True,
                evidence_policy="reject",
                on_similar="merge",
            )
            if action in ("created", "updated", "merged"):
                counts["saved"] += 1
            else:
                counts["rejected"] += 1
        else:  # context
            if confidence < max(min_confidence, 0.85):
                counts["rejected"] += 1
                continue
            _, action = store.save(
                category="context",
                title=title,
                content=content,
                scope=scope,
                tags=tags,
                importance=2,
                respect_tombstones=True,
                on_similar="merge",
            )
            if action in ("created", "updated", "merged"):
                counts["saved"] += 1
            else:
                counts["rejected"] += 1

    return counts
