"""Fuzzy wake-word matching and strict voice confirmation parsing."""

from __future__ import annotations

import re
import string
from collections.abc import Sequence
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"[^\s]+")
_STRIP_EDGE_CHARS = string.punctuation + "“”‘’…—–"
_LEADING_CMD_TRIM = " \t\r\n,.;:!?-—–"
# What may be said before the wake word.
_OPENINGS = (
    ("good", "morning"),
    ("good", "afternoon"),
    ("good", "evening"),
    ("hey",),
    ("hi",),
    ("hello",),
    ("okay",),
    ("ok",),
)
# Letters that may differ from the wake word, for each setting.
SENSITIVITY = {"strict": 0, "normal": 1, "relaxed": 2}
# A short name resembles too many words to allow more than one wrong letter.
_SHORT_NAME = 4

_DENY_PHRASES = frozenset(
    {
        "no",
        "no cancel",
        "no cancel it",
        "no deny",
        "no stop",
        "no abort",
        "no thanks",
        "no thank you",
        "no dont",
        "no do not",
        "nope",
        "nah",
        "cancel",
        "cancel it",
        "deny",
        "deny it",
        "abort",
        "stop",
        "stop it",
        "dont",
        "do not",
        "never mind",
        "nevermind",
        "reject",
        "decline",
    }
)

_ALLOW_PHRASES = frozenset(
    {
        "yes",
        "yes allow",
        "yes allow it",
        "yes approve",
        "yes approve it",
        "yes confirm",
        "yes confirm it",
        "yes i confirm",
        "yes please confirm",
        "yes proceed",
        "yes go ahead",
        "yes do it",
        "yes please",
        "yes sure",
        "yes execute",
        "yes run it",
        "allow",
        "allow it",
        "approve",
        "approve it",
        "confirm",
        "confirmed",
        "confirm it",
        "i confirm",
        "proceed",
        "go ahead",
        "do it",
        "yeah",
        "yep",
        "yup",
        "sure",
        "ok",
        "okay",
    }
)

_DESTRUCTIVE_ALLOW_PHRASES = frozenset(
    {
        "yes confirm",
        "yes confirm it",
        "yes i confirm",
        "yes please confirm",
        "yes allow",
        "yes allow it",
        "yes approve",
        "yes approve it",
        "yes proceed",
        "yes delete",
        "yes delete it",
        "yes execute",
        "yes run it",
        "confirm",
        "confirmed",
        "confirm it",
        "confirm delete",
        "i confirm",
    }
)


@dataclass(frozen=True)
class WakeMatch:
    """Result of checking a transcript for the leading wake word."""

    matched: bool
    command_text: str
    raw_text: str


def levenshtein_distance(a: str, b: str) -> int:
    """Compute iterative Levenshtein edit distance between two strings."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a

    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr.append(
                min(
                    curr[j - 1] + 1,  # insertion
                    prev[j] + 1,  # deletion
                    prev[j - 1] + cost,  # substitution
                )
            )
        prev = curr
    return prev[-1]


def _normalize_token(token: str) -> str:
    cleaned = token.strip(_STRIP_EDGE_CHARS).lower()
    cleaned = cleaned.replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]", "", cleaned)


def _normalize_phrase(text: str) -> str:
    lowered = text.lower().replace("'", "").replace("’", "")
    cleaned = re.sub(r"[^a-z0-9\s]", " ", lowered)
    return " ".join(cleaned.split())


class WakeWordMatcher:
    """Fuzzy Levenshtein matcher for leading wake phrases."""

    def __init__(
        self,
        wake_word: str = "alfred",
        aliases: Sequence[str] = (),
        max_distance: int = 2,
    ) -> None:
        self.wake_word = wake_word
        self.aliases = tuple(aliases)
        self.max_distance = max(0, int(max_distance))

        targets: list[str] = []
        for candidate in (wake_word, *aliases):
            norm = _normalize_token(candidate)
            if norm and norm not in targets:
                targets.append(norm)
        self._targets = tuple(targets)

    def _matches_target(self, token: str, *, max_dist: int) -> bool:
        if not token or not self._targets:
            return False
        for target in self._targets:
            allowed = min(1, max_dist) if len(target) <= _SHORT_NAME else max_dist
            if levenshtein_distance(token, target) <= allowed:
                return True
        return False

    def _end_of_name(self, tokens: Sequence[tuple[str, int]]) -> int | None:
        """Return where the wake word ends if these words start with it, whole or split in two."""
        if not tokens:
            return None
        if self._matches_target(tokens[0][0], max_dist=self.max_distance):
            return tokens[0][1]
        if (
            len(tokens) >= 2
            and len(tokens[0][0]) >= 2
            and len(tokens[1][0]) >= 2
            and self._matches_target(
                tokens[0][0] + tokens[1][0], max_dist=min(1, self.max_distance)
            )
        ):
            return tokens[1][1]
        return None

    def match(self, transcript: str) -> WakeMatch:
        """Check whether transcript starts with the wake word, after an optional greeting."""
        raw = transcript or ""
        if not raw.strip() or not self._targets:
            return WakeMatch(matched=False, command_text="", raw_text=raw)

        tokens: list[tuple[str, int]] = []
        for m in _TOKEN_RE.finditer(raw):
            norm = _normalize_token(m.group(0))
            if norm:
                tokens.append((norm, m.end()))
            if len(tokens) == 4:
                break

        if not tokens:
            return WakeMatch(matched=False, command_text="", raw_text=raw)

        end_pos = self._end_of_name(tokens)
        if end_pos is None:
            words = [word for word, _ in tokens]
            for opening in _OPENINGS:
                if tuple(words[: len(opening)]) == opening:
                    end_pos = self._end_of_name(tokens[len(opening) :])
                    break

        if end_pos is None:
            return WakeMatch(matched=False, command_text="", raw_text=raw)

        command = raw[end_pos:].lstrip(_LEADING_CMD_TRIM).strip()
        if command and _normalize_phrase(command) == "":
            command = ""
        return WakeMatch(matched=True, command_text=command, raw_text=raw)


def parse_voice_confirmation(transcript: str, destructive: bool = False) -> bool | None:
    """Strictly parse a spoken confirmation; return True, False, or None if ambiguous."""
    normalized = _normalize_phrase(transcript or "")
    if not normalized:
        return None
    if normalized in _DENY_PHRASES:
        return False
    allow_set = _DESTRUCTIVE_ALLOW_PHRASES if destructive else _ALLOW_PHRASES
    if normalized in allow_set:
        return True
    return None
