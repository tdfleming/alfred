"""Recognizes when the user asks for a new chat.

This is done here rather than by the model, so it is immediate, and nothing Alfred reads in an
email or on a page can cause it.
"""

from __future__ import annotations

import re

_NEW_CHAT_RE = re.compile(
    r"(?:(?:hey|hi|ok|okay)[\s,]+)?(?:alfred[\s,]+)?"
    r"(?:(?:please|just|now|can\s+(?:you|we|i)|could\s+(?:you|we|i)|would\s+you|let's|let\s+us"
    r"|i(?:'d\s+like|\s+would\s+like|\s+want)(?:\s+you)?\s+to)[\s,]+)*"
    r"(?:(?:start|open|begin|create|make|have|switch\s+to|go\s+to|give\s+me|i\s+want|i\s+need)\s+)?"
    r"(?:(?:up|over\s+in|over\s+with)\s+)?(?:an?\s+)?(?:brand\s+new|new|fresh|blank|empty)\s+"
    r"(?:chat|conversation|chat\s+session)"
    r"(?:[\s,]+(?:please|now|for\s+me|alfred))*"
    # Nothing more, or clearly something else to do. "A new chat in Slack" is neither.
    r"(?:\s*$|\s*[.?!,;:]+\s*(?:(?:and|then)\b[\s,]*)*|\s+(?:and|then)\b[\s,]*(?:then\b[\s,]*)?)"
    r"(?P<request>.*)",
    re.IGNORECASE | re.DOTALL,
)
_POLITE_RE = re.compile(r"(?:please|thanks|thank\s+you|alfred|now)", re.IGNORECASE)


def match_new_chat(user_text: str) -> str | None:
    """Return what to do in the new chat ("" for nothing yet), or None if none was asked for."""
    match = _NEW_CHAT_RE.fullmatch((user_text or "").strip().replace("’", "'"))
    if match is None:
        return None
    request = match["request"].strip()
    if not any(ch.isalnum() for ch in request) or _POLITE_RE.fullmatch(request.strip(" .,!?")):
        return ""
    return request[0].upper() + request[1:]
