"""Choosing how much of a chat to send to the model."""

from __future__ import annotations

import json
from typing import Any

from alfred.brain.steps import WINDOW_ONLY

# The local model reads about 4,000 new tokens a second, but reuses what it has already read if
# the start of the chat is unchanged. So history is cut rarely and by half, not a little every
# turn. Everything is read again after a cut, on reopening a chat, and when the reasoning effort
# changes, and this limit keeps that wait to about six seconds.
MAX_HISTORY_TOKENS = 24_000
# For a server that does not report its context size.
UNKNOWN_CONTEXT_HISTORY_TOKENS = 8_000

OMITTED_NOTE = (
    "The start of this chat is no longer shown to you. If the user refers to something you "
    "cannot see, say so instead of guessing."
)


def estimate_tokens(value: Any) -> int:
    """Estimate tokens on the high side, including for code and non-English text."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return len(text.encode("utf-8", errors="replace")) // 3 + 8


def history_budget(context_length: int | None) -> int:
    """Return the history limit for a model, leaving most of a small context for the turn."""
    if not context_length:
        return UNKNOWN_CONTEXT_HISTORY_TOKENS
    return min(MAX_HISTORY_TOKENS, context_length // 4)


def select_history(
    history: list[dict[str, Any]], budget: int
) -> tuple[list[dict[str, Any]], bool]:
    """Return the recent part of a chat that fits, and whether anything was left out.

    Whole exchanges are kept or dropped: a user message with everything up to the next one. The
    cut depends only on the messages so far, so later turns repeat it exactly until the limit is
    reached again.
    """
    starts: list[int] = []
    sizes: list[int] = []
    for idx, msg in enumerate(history):
        if msg["role"] == "user" or not starts:
            starts.append(idx)
            sizes.append(0)
        sizes[-1] += estimate_tokens(msg["content"])
        records = [
            {key: value for key, value in record.items() if key not in WINDOW_ONLY}
            for record in msg.get("tool_records") or []
        ]
        sizes[-1] += estimate_tokens(records or "")

    first = total = 0
    for idx, size in enumerate(sizes):
        total += size
        if total > budget:
            while first <= idx and total > budget // 2:
                total -= sizes[first]
                first += 1
    if sizes and first == len(sizes) and sizes[-1] <= budget * 2:
        # Keep an unusually long last exchange, so "continue" still makes sense.
        first -= 1
    if first == len(starts):
        return [], bool(history)
    return history[starts[first] :], first > 0
