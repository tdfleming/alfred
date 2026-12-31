"""SQLite WAL-backed persistent memory, conversation history, and action log store."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _summarize_title(content: str, max_len: int = 60) -> str:
    """Collapse whitespace and truncate a message snippet for a session title."""
    collapsed = " ".join(content.split())
    if not collapsed:
        return ""
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


class SessionSummary(BaseModel):
    """Lightweight summary of a persisted conversation session."""

    id: str
    title: str | None = None
    created_at: str
    updated_at: str
    message_count: int = 0


class MemoryFact(BaseModel):
    """A persistent user-remembered fact stored across sessions."""

    id: int
    content: str
    created_at: str


class ActionLogEntry(BaseModel):
    """Structured audit record for tool execution attempts."""

    id: int | None = None
    timestamp: str = Field(default_factory=_utc_now_iso)
    tool_name: str
    safety_tier: str
    decision: str
    status: str
    duration_ms: int
    args_redacted: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""


class MemoryStore:
    """Thread-safe SQLite store (WAL mode) for memories, sessions, and audit logs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_session_id
                    ON messages(session_id, id);

                CREATE TABLE IF NOT EXISTS action_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    safety_tier TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    args_redacted TEXT NOT NULL,
                    summary TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_action_logs_id_desc
                    ON action_logs(id DESC);
                """
            )

    def add_memory(self, content: str) -> MemoryFact:
        """Persist a new memory fact and return it."""
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("Memory content cannot be empty")
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO memories (content, created_at) VALUES (?, ?)",
                (cleaned, now),
            )
            fact_id = int(cursor.lastrowid)
        return MemoryFact(id=fact_id, content=cleaned, created_at=now)

    def list_memories(self) -> list[MemoryFact]:
        """Return all stored memory facts ordered by creation order."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, content, created_at FROM memories ORDER BY id ASC"
            ).fetchall()
        return [
            MemoryFact(id=int(row["id"]), content=row["content"], created_at=row["created_at"])
            for row in rows
        ]

    def delete_memory(self, fact_id: int) -> bool:
        """Delete a memory fact by ID; return True if a row was deleted."""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute("DELETE FROM memories WHERE id = ?", (fact_id,))
            return cursor.rowcount > 0

    def create_session(self, title: str | None = None) -> str:
        """Create a new conversation session and return its ID."""
        session_id = uuid.uuid4().hex
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO sessions (id, title, created_at) VALUES (?, ?, ?)",
                (session_id, title, now),
            )
        return session_id

    def append_message(self, session_id: str, role: str, content: str) -> None:
        """Append a message to a session, auto-creating the session record if needed."""
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at) VALUES (?, NULL, ?)",
                (session_id, now),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, content, now),
            )
            if role == "user":
                snippet = _summarize_title(content)
                if snippet:
                    conn.execute(
                        """
                        UPDATE sessions
                        SET title = ?
                        WHERE id = ? AND (title IS NULL OR TRIM(title) = '')
                        """,
                        (snippet, session_id),
                    )

    def get_messages(self, session_id: str, limit: int | None = None) -> list[dict[str, str]]:
        """Return messages for a session in chronological order."""
        with self._lock, closing(self._connect()) as conn:
            if limit is not None:
                rows = conn.execute(
                    """
                    SELECT id, role, content, created_at
                    FROM (
                        SELECT id, role, content, created_at
                        FROM messages
                        WHERE session_id = ?
                        ORDER BY id DESC
                        LIMIT ?
                    )
                    ORDER BY id ASC
                    """,
                    (session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, role, content, created_at
                    FROM messages
                    WHERE session_id = ?
                    ORDER BY id ASC
                    """,
                    (session_id,),
                ).fetchall()
        return [
            {
                "id": str(row["id"]),
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    @staticmethod
    def _row_to_session_summary(row: sqlite3.Row) -> SessionSummary:
        raw_title = row["title"]
        if isinstance(raw_title, str) and raw_title.strip():
            title: str | None = raw_title.strip()
        else:
            first_user = row["first_user_message"]
            derived = _summarize_title(first_user) if isinstance(first_user, str) else ""
            title = derived or None
        return SessionSummary(
            id=str(row["id"]),
            title=title,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            message_count=int(row["message_count"]),
        )

    def list_sessions(self, limit: int = 50) -> list[SessionSummary]:
        """Return persisted sessions ordered by most recent activity first."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT
                    s.id,
                    s.title,
                    s.created_at,
                    COALESCE(MAX(m.created_at), s.created_at) AS updated_at,
                    COUNT(m.id) AS message_count,
                    (
                        SELECT m2.content
                        FROM messages m2
                        WHERE m2.session_id = s.id AND m2.role = 'user'
                        ORDER BY m2.id ASC
                        LIMIT 1
                    ) AS first_user_message
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id
                GROUP BY s.id
                ORDER BY
                    COALESCE(MAX(m.created_at), s.created_at) DESC,
                    COALESCE(MAX(m.id), 0) DESC,
                    s.rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_session_summary(row) for row in rows]

    def get_session(self, session_id: str) -> SessionSummary | None:
        """Return summary metadata for a single session, or None if not found."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    s.id,
                    s.title,
                    s.created_at,
                    COALESCE(MAX(m.created_at), s.created_at) AS updated_at,
                    COUNT(m.id) AS message_count,
                    (
                        SELECT m2.content
                        FROM messages m2
                        WHERE m2.session_id = s.id AND m2.role = 'user'
                        ORDER BY m2.id ASC
                        LIMIT 1
                    ) AS first_user_message
                FROM sessions s
                LEFT JOIN messages m ON m.session_id = s.id
                WHERE s.id = ?
                GROUP BY s.id
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_session_summary(row)

    def get_latest_session_id(self) -> str | None:
        """Return the ID of the most recently active session, or None if empty."""
        sessions = self.list_sessions(limit=1)
        return sessions[0].id if sessions else None

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and cascade-delete its messages; return True if deleted."""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return cursor.rowcount > 0

    def record_action(self, entry: ActionLogEntry) -> ActionLogEntry:
        """Insert a tool action audit record and return it with its assigned ID."""
        args_json = json.dumps(entry.args_redacted, ensure_ascii=False)
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO action_logs (
                    timestamp, tool_name, safety_tier, decision, status,
                    duration_ms, args_redacted, summary
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.timestamp,
                    entry.tool_name,
                    entry.safety_tier,
                    entry.decision,
                    entry.status,
                    entry.duration_ms,
                    args_json,
                    entry.summary,
                ),
            )
            assigned_id = int(cursor.lastrowid)
        return entry.model_copy(update={"id": assigned_id})

    def list_actions(self, limit: int = 100) -> list[ActionLogEntry]:
        """Return recent tool action audit records ordered newest first."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, timestamp, tool_name, safety_tier, decision, status,
                       duration_ms, args_redacted, summary
                FROM action_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        results: list[ActionLogEntry] = []
        for row in rows:
            raw_args = row["args_redacted"]
            parsed_args = json.loads(raw_args) if raw_args else {}
            results.append(
                ActionLogEntry(
                    id=int(row["id"]),
                    timestamp=row["timestamp"],
                    tool_name=row["tool_name"],
                    safety_tier=row["safety_tier"],
                    decision=row["decision"],
                    status=row["status"],
                    duration_ms=int(row["duration_ms"]),
                    args_redacted=parsed_args,
                    summary=row["summary"],
                )
            )
        return results
