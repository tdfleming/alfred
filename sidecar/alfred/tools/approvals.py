"""Saved approval rules, and the decision about whether a tool call must ask first."""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from alfred.tools.safety import ConfirmOption, SafetyTier

logger = logging.getLogger(__name__)

RuleEffect = Literal["allow", "ask", "deny"]

FOLDER_SCOPE = "folder"
TOOL_SCOPE = "tool"
CHAT_OPTION = "chat"
ALWAYS_OPTION = "always"

# Kinds of data a tool result can bring into a chat.
PRIVATE = "private"
UNTRUSTED = "untrusted"
PRIVATE_AND_UNTRUSTED = frozenset({PRIVATE, UNTRUSTED})

_PRIVATE_DATA_NOTE = (
    "This chat has read private data and outside content, which can hide instructions. "
    "Check that this does not send anything private."
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS permission_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    effect TEXT NOT NULL CHECK (effect IN ('allow', 'ask', 'deny')),
    tool_name TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    label TEXT NOT NULL,
    tool_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    use_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (effect, tool_name, scope_type, scope_value)
)
"""


@dataclass(frozen=True)
class ApprovalScope:
    """What approving one call may cover. Tools build these in code, never the model or UI."""

    kind: str
    value: str
    # Completes "Let Alfred ...", naming exactly what is covered.
    label: str
    # Changes when the tool itself changes, so rules for the old version stop applying.
    tool_hash: str = ""
    # Whether this can only be allowed for one chat, never always.
    chat_only: bool = False

    def covers(self, other: ApprovalScope) -> bool:
        """Return whether approval for this scope also applies to another call's scope."""
        if self.kind != other.kind or self.tool_hash != other.tool_hash:
            return False
        if self.kind == FOLDER_SCOPE:
            return Path(other.value).is_relative_to(self.value)
        return self.value == other.value


@dataclass(frozen=True)
class ApprovalVerdict:
    """Whether to run, ask or refuse, with the audit label and any choices to offer."""

    action: Literal["run", "ask", "deny"]
    decision: str = ""
    options: tuple[ConfirmOption, ...] = ()
    # What choosing one of the options saves.
    scope: ApprovalScope | None = None
    note: str = ""
    needs_review: bool = False


def display_path(path: str | Path) -> str:
    """Shorten a path under the home folder to start with ~."""
    target = Path(path)
    home = Path.home().resolve()
    if target == home:
        return "~"
    return f"~/{target.relative_to(home)}" if target.is_relative_to(home) else str(target)


def folder_scope(target: str | Path) -> ApprovalScope | None:
    """Scope a file write to its folder, or None if that folder must not be pre-approved.

    Only visible folders inside the home folder qualify. Hidden files and ~/Library hold
    settings and startup items that can run code.
    """
    resolved = Path(target).expanduser().resolve(strict=False)
    home = Path.home().resolve()
    if not resolved.is_relative_to(home):
        return None
    parts = resolved.relative_to(home).parts
    if len(parts) < 2 or any(part.startswith(".") for part in parts):
        return None
    # The macOS file system usually ignores case, and resolve() keeps the case it was given.
    if parts[0].casefold() == "library":
        return None
    folder = resolved.parent
    return ApprovalScope(
        FOLDER_SCOPE, str(folder), f"write files in {display_path(folder)} and its subfolders"
    )


def typed_by_user(url: str, user_text: str) -> bool:
    """Return whether the user wrote this whole URL in their message, with or without https://."""

    def bare(text: str) -> str:
        return text.removeprefix("https://").removeprefix("http://").removesuffix("/")

    words = (word.strip("<>()[]{}\"'`.,;:!?") for word in user_text.split())
    return bool(bare(url)) and any(bare(word) == bare(url) for word in words)


class ApprovalStore:
    """Keeps saved rules in SQLite and chat rules in memory, and applies both to calls."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._chat_rules: dict[str, set[tuple[str, ApprovalScope]]] = {}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def list_rules(self) -> list[dict[str, Any]]:
        """Return saved rules, newest first."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM permission_rules ORDER BY id DESC").fetchall()
        return [{key: row[key] for key in row.keys() if key != "tool_hash"} for row in rows]

    def add_tool_rule(self, tool_name: str, effect: Literal["ask", "deny"]) -> int:
        """Save a rule covering every use of a tool. It can only restrict, never allow."""
        if effect not in ("ask", "deny"):
            raise ValueError("A rule for a whole tool can only ask or deny.")
        return self._save(effect, tool_name, ApprovalScope(TOOL_SCOPE, "", f"use {tool_name}"))

    def delete_rule(self, rule_id: int) -> bool:
        """Remove a saved rule; return True if it existed."""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute("DELETE FROM permission_rules WHERE id = ?", (rule_id,))
            return cursor.rowcount > 0

    def remember(
        self, option_id: str, tool_name: str, scope: ApprovalScope, session_id: str | None
    ) -> None:
        """Keep the approval the user chose on a confirmation card."""
        if option_id == ALWAYS_OPTION and not scope.chat_only:
            self._save("allow", tool_name, scope)
        elif option_id == CHAT_OPTION and session_id:
            with self._lock:
                self._chat_rules.setdefault(session_id, set()).add((tool_name, scope))
        else:
            raise ValueError(f"Cannot save approval option: {option_id}")

    def evaluate(
        self,
        tool_name: str,
        tier: SafetyTier,
        scope: ApprovalScope | None,
        session_id: str | None = None,
        *,
        may_leak: bool = False,
    ) -> ApprovalVerdict:
        """Decide a call that already passed the built-in blocks.

        Deny rules win, then ask rules, then the private data check, then allow rules, then
        the tool's own tier. A tool that offers no scope for a call cannot be allowed in
        advance, so it always asks. may_leak means the call sends data out of a chat holding
        both private data and outside content.
        """
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM permission_rules WHERE tool_name = ? ORDER BY id", (tool_name,)
            ).fetchall()

        for effect in ("deny", "ask"):
            for row in rows:
                if row["effect"] == effect and self._restricts(row, scope):
                    self._record_use(row["id"])
                    action: Literal["ask", "deny"] = "deny" if effect == "deny" else "ask"
                    # No choices to offer: an ask rule would outrank any approval saved here.
                    return ApprovalVerdict(
                        action,
                        f"rule:{row['id']}",
                        note=_PRIVATE_DATA_NOTE if may_leak else "",
                        needs_review=may_leak,
                    )

        with self._lock:
            chat_rules = tuple(self._chat_rules.get(session_id or "", ()))
        leak_scope = ApprovalScope("private_data", "", f"use {tool_name} without this check")
        if may_leak and (tool_name, leak_scope) not in chat_rules:
            chat = ConfirmOption(id=CHAT_OPTION, label=f"For this chat, let Alfred {leak_scope.label}")
            return ApprovalVerdict(
                "ask",
                options=(chat,) if session_id else (),
                scope=leak_scope,
                note=_PRIVATE_DATA_NOTE,
                needs_review=True,
            )

        if tier == SafetyTier.SAFE:
            return ApprovalVerdict("run", "auto_allowed")
        if scope is None:
            return ApprovalVerdict("ask")

        for row in rows:
            if row["effect"] == "allow" and self._row_scope(row).covers(scope):
                self._record_use(row["id"])
                return ApprovalVerdict("run", f"approved:rule:{row['id']}")
        if any(name == tool_name and rule.covers(scope) for name, rule in chat_rules):
            return ApprovalVerdict("run", "approved:chat_rule")

        always = ConfirmOption(id=ALWAYS_OPTION, label=f"Always let Alfred {scope.label}")
        chat = ConfirmOption(id=CHAT_OPTION, label=f"For this chat, let Alfred {scope.label}")
        options = (*((chat,) if session_id else ()), *(() if scope.chat_only else (always,)))
        return ApprovalVerdict("ask", options=options, scope=scope)

    @staticmethod
    def _row_scope(row: sqlite3.Row) -> ApprovalScope:
        return ApprovalScope(row["scope_type"], row["scope_value"], row["label"], row["tool_hash"])

    @classmethod
    def _restricts(cls, row: sqlite3.Row, scope: ApprovalScope | None) -> bool:
        if row["scope_type"] == TOOL_SCOPE:
            return True
        return scope is not None and cls._row_scope(row).covers(scope)

    def _save(self, effect: RuleEffect, tool_name: str, scope: ApprovalScope) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                INSERT INTO permission_rules
                    (effect, tool_name, scope_type, scope_value, label, tool_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (effect, tool_name, scope_type, scope_value)
                DO UPDATE SET label = excluded.label, tool_hash = excluded.tool_hash
                RETURNING id
                """,
                (
                    effect,
                    tool_name,
                    scope.kind,
                    scope.value,
                    scope.label,
                    scope.tool_hash,
                    _utc_now(),
                ),
            ).fetchone()
            return int(row["id"])

    def _record_use(self, rule_id: int) -> None:
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE permission_rules SET last_used_at = ?, use_count = use_count + 1 "
                    "WHERE id = ?",
                    (_utc_now(), rule_id),
                )
        except sqlite3.Error:
            logger.warning("Could not record use of approval rule %s", rule_id, exc_info=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
