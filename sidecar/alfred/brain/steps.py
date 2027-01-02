"""What the window shows about each tool call behind a reply."""

from __future__ import annotations

import json
from typing import Any

# How the result of a step is saved if its tool's results are not kept.
NOT_KEPT = "[Not kept after that turn. Use the tool again if you need it.]"
# Parts of a saved step that the model isn't given.
WINDOW_ONLY = frozenset({"summary", "approval", "duration_ms"})


def approval(decision: str) -> str:
    """Return who decided about a step, from what the action log records, or "" if nobody had to."""
    verdict, _, source = decision.partition(":")
    if verdict not in ("approved", "denied"):
        return ""
    if source.startswith("rule:"):
        return "rule"
    if source == "chat_rule":
        return "chat"
    if source == "target_changed":
        return "changed"
    return "user_changed" if source.endswith(":edited") else "user"


def step_view(record: dict[str, Any], step_id: str) -> dict[str, Any]:
    """Return a saved tool call as the window shows it. Older ones have no summary or approval."""
    result = record.get("result", "")
    if not isinstance(result, str):
        result = json.dumps(result, ensure_ascii=False)
    kept = not result.startswith(NOT_KEPT)
    return {
        "id": step_id,
        "name": record.get("name", ""),
        "summary": record.get("summary", ""),
        "status": record.get("status", "ok"),
        "approval": record.get("approval", ""),
        "duration_ms": record.get("duration_ms"),
        "arguments": record.get("arguments") or {},
        "result": result if kept else "",
        "kept": kept,
    }
