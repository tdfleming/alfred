"""SQLite WAL-backed persistent memory, conversation history, and action log store."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from alfred.brain.search import MARK_END, MARK_START, Match, create_indexes
from alfred.brain.steps import step_view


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
    pinned: bool = False


class MemoryFact(BaseModel):
    """A persistent user-remembered fact stored across sessions."""

    id: int
    content: str
    created_at: str
    # The chat it was saved in, and that chat's name if it still exists.
    session_id: str | None = None
    session_title: str | None = None
    # Never in the prompt. Found only by searching, which marks the chat as private.
    private: bool = False
    # First in line for the prompt when there are too many memories for all to fit.
    pinned: bool = False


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


class CodingJobRecord(BaseModel):
    """Persisted coding task delegated to agy or claude."""

    id: str
    agent: str
    mode: str
    project_path: str
    prompt: str
    status: str
    cli_session_id: str | None = None
    rex_session_id: str | None = None
    rex_block_id: str | None = None
    output: str = ""
    error: str = ""
    exit_code: int | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    # What it is doing or has done, newest last.
    steps: list[str] = Field(default_factory=list)
    # The separate copy it works in, as worktrees.WorkCopy, while there is one.
    work_copy: dict[str, Any] | None = None
    # The files as the agent left them: the name git gave them.
    snapshot: str = ""
    # What Alfred's own run of the project's tests showed.
    tests: dict[str, Any] | None = None
    # What the user chose: "used" or "discarded".
    outcome: str = ""
    # What the agent is waiting for, as coding_requests.AgentRequest.
    request: dict[str, Any] | None = None


_CODING_JOB_JSON = frozenset({"steps", "work_copy", "tests", "request"})
_CODING_JOB_UPDATABLE_FIELDS = frozenset(
    {
        "prompt",
        "steps",
        "work_copy",
        "snapshot",
        "tests",
        "outcome",
        "request",
        "status",
        "cli_session_id",
        "rex_session_id",
        "rex_block_id",
        "output",
        "error",
        "exit_code",
        "started_at",
        "finished_at",
    }
)


# Memories in every prompt may take up this much. About 1,000 tokens.
MAX_LOADED_MEMORY_CHARS = 4_000


def loaded_memories(facts: list[MemoryFact]) -> list[MemoryFact]:
    """Return the memories to put in every prompt: pinned ones, then the newest that fit.

    The choice depends only on the memories, so the prompt stays the same between changes.
    """
    chosen: set[int] = set()
    space = MAX_LOADED_MEMORY_CHARS
    for fact in sorted(facts, key=lambda fact: (fact.pinned, fact.id), reverse=True):
        if not fact.private and len(fact.content) <= space:
            space -= len(fact.content)
            chosen.add(fact.id)
    return [fact for fact in facts if fact.id in chosen]


_MEMORY_FACT = """
SELECT m.id, m.content, m.created_at, m.session_id, m.private, m.pinned, s.title AS session_title
FROM memories m LEFT JOIN sessions s ON s.id = m.session_id
"""
_SESSION_SUMMARY = """
SELECT
    s.id,
    s.title,
    s.created_at,
    s.pinned,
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
"""
_NEWEST_FIRST = (
    "COALESCE(MAX(m.created_at), s.created_at) DESC, COALESCE(MAX(m.id), 0) DESC, s.rowid DESC"
)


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
                    created_at TEXT NOT NULL,
                    data_labels TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    tool_records TEXT,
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

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS coding_jobs (
                    id TEXT PRIMARY KEY,
                    agent TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    project_path TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    cli_session_id TEXT,
                    rex_session_id TEXT,
                    rex_block_id TEXT,
                    output TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    exit_code INTEGER,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_coding_jobs_created_at
                    ON coding_jobs(created_at DESC);
                """
            )
            # Databases created before tool_records existed need the column added.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
            if "tool_records" not in columns:
                conn.execute("ALTER TABLE messages ADD COLUMN tool_records TEXT")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
            if "pinned" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            if "data_labels" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN data_labels TEXT NOT NULL DEFAULT ''")
                # What older chats read is unknown, so any that used a tool get every label.
                conn.execute(
                    """
                    UPDATE sessions SET data_labels = 'private,untrusted'
                    WHERE id IN (SELECT session_id FROM messages WHERE tool_records IS NOT NULL)
                    """
                )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
            if "session_id" not in columns:
                conn.execute("ALTER TABLE memories ADD COLUMN session_id TEXT")
                conn.execute("ALTER TABLE memories ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(coding_jobs)")}
            if "steps" not in columns:
                for name in ("steps", "work_copy", "snapshot", "tests", "outcome"):
                    conn.execute(f"ALTER TABLE coding_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            if "request" not in columns:
                conn.execute("ALTER TABLE coding_jobs ADD COLUMN request TEXT NOT NULL DEFAULT ''")
            create_indexes(conn)

    def add_memory(
        self, content: str, *, session_id: str | None = None, private: bool = False
    ) -> MemoryFact:
        """Persist a new memory fact, with the chat it came from, and return it."""
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("Memory content cannot be empty")
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO memories (content, created_at, session_id, private) "
                "VALUES (?, ?, ?, ?)",
                (cleaned, _utc_now_iso(), session_id, private),
            )
            fact_id = int(cursor.lastrowid)
        fact = self.get_memory(fact_id)
        assert fact is not None
        return fact

    def list_memories(self) -> list[MemoryFact]:
        """Return all stored memory facts ordered by creation order."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(f"{_MEMORY_FACT} ORDER BY m.id").fetchall()
        return [MemoryFact.model_validate(dict(row)) for row in rows]

    def get_memory(self, fact_id: int) -> MemoryFact | None:
        """Return one memory fact, or None if it does not exist."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"{_MEMORY_FACT} WHERE m.id = ?", (fact_id,)).fetchone()
        return MemoryFact.model_validate(dict(row)) if row is not None else None

    def update_memory(
        self,
        fact_id: int,
        *,
        content: str | None = None,
        session_id: str | None = None,
        private: bool | None = None,
        pinned: bool | None = None,
    ) -> MemoryFact | None:
        """Change what is given and keep the rest. New content is dated now."""
        cleaned = content.strip() if content is not None else None
        if cleaned == "":
            raise ValueError("Memory content cannot be empty")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE memories SET
                    content = COALESCE(?1, content),
                    created_at = CASE WHEN ?1 IS NULL THEN created_at ELSE ?2 END,
                    session_id = COALESCE(?3, session_id),
                    private = COALESCE(?4, private),
                    pinned = COALESCE(?5, pinned)
                WHERE id = ?6
                """,
                (cleaned, _utc_now_iso(), session_id, private, pinned, fact_id),
            )
        return self.get_memory(fact_id)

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

    def get_data_labels(self, session_id: str) -> frozenset[str]:
        """Return the kinds of data tools have brought into a session."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT data_labels FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return frozenset(filter(None, row["data_labels"].split(","))) if row else frozenset()

    def add_data_labels(self, session_id: str, labels: frozenset[str]) -> None:
        """Record more kinds of data in a session. Labels are never removed."""
        with self._lock:
            current = self.get_data_labels(session_id)
            if labels <= current:
                return
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE sessions SET data_labels = ? WHERE id = ?",
                    (",".join(sorted(current | labels)), session_id),
                )

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        tool_records: list[dict[str, Any]] | None = None,
    ) -> None:
        """Append a message to a session, auto-creating the session record if needed.

        tool_records describes the tool calls made while producing an assistant message.
        """
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at) VALUES (?, NULL, ?)",
                (session_id, now),
            )
            conn.execute(
                """
                INSERT INTO messages (session_id, role, content, created_at, tool_records)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    role,
                    content,
                    now,
                    json.dumps(tool_records, ensure_ascii=False) if tool_records else None,
                ),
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

    def get_messages(
        self,
        session_id: str,
        limit: int | None = None,
        *,
        include_tool_records: bool = False,
        include_steps: bool = False,
    ) -> list[dict[str, Any]]:
        """Return messages for a session in chronological order.

        With include_steps, a reply that used tools has `steps`, as the window shows them.
        A reply that used web pages has `sources`, the pages that were really opened for it.
        """
        with self._lock, closing(self._connect()) as conn:
            if limit is not None:
                rows = conn.execute(
                    """
                    SELECT id, role, content, created_at, tool_records
                    FROM (
                        SELECT id, role, content, created_at, tool_records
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
                    SELECT id, role, content, created_at, tool_records
                    FROM messages
                    WHERE session_id = ?
                    ORDER BY id ASC
                    """,
                    (session_id,),
                ).fetchall()
        messages: list[dict[str, Any]] = []
        for row in rows:
            message = {key: row[key] for key in ("role", "content", "created_at")}
            message["id"] = str(row["id"])
            records = json.loads(row["tool_records"] or "[]")
            if include_tool_records:
                message["tool_records"] = records
            if include_steps and records:
                message["steps"] = [
                    step_view(record, f"{row['id']}-{index}") for index, record in enumerate(records)
                ]
            sources: dict[tuple[str | None, str | None], dict[str, str]] = {}
            for record in records:
                # Replies saved before 0.15.0 have one source for each record.
                for item in [*record.get("sources", []), *filter(None, [record.get("source")])]:
                    sources.setdefault((item.get("url"), item.get("path")), item)
            if sources:
                message["sources"] = list(sources.values())
            messages.append(message)
        return messages

    def get_last_sources(self, session_id: str | None) -> list[dict[str, str]]:
        """Return the sources of a session's latest message, if it is a reply that has any."""
        latest = self.get_messages(session_id, limit=1) if session_id else []
        return latest[0].get("sources", []) if latest else []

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
            pinned=bool(row["pinned"]),
        )

    def list_sessions(self, limit: int = 50) -> list[SessionSummary]:
        """Return pinned sessions, then the rest, each ordered by most recent activity first."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"{_SESSION_SUMMARY} GROUP BY s.id ORDER BY s.pinned DESC, {_NEWEST_FIRST} LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_session_summary(row) for row in rows]

    def get_session(self, session_id: str) -> SessionSummary | None:
        """Return summary metadata for a single session, or None if not found."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"{_SESSION_SUMMARY} WHERE s.id = ? GROUP BY s.id", (session_id,)
            ).fetchone()
        return self._row_to_session_summary(row) if row is not None else None

    def get_latest_session_id(self) -> str | None:
        """Return the ID of the most recently active session, or None if empty."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"{_SESSION_SUMMARY} GROUP BY s.id ORDER BY {_NEWEST_FIRST} LIMIT 1"
            ).fetchone()
        return str(row["id"]) if row is not None else None

    def update_session(
        self, session_id: str, *, title: str | None = None, pinned: bool | None = None
    ) -> bool:
        """Rename or pin a session; return whether it exists."""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE sessions SET title = COALESCE(?, title), pinned = COALESCE(?, pinned) "
                "WHERE id = ?",
                (title, pinned, session_id),
            )
            return cursor.rowcount > 0

    def search_messages(
        self, query: str, limit: int, *, exclude_session: str | None = None, words: int = 24
    ) -> list[Match]:
        """Return the messages that best match an FTS5 query."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT m.id, m.session_id, m.created_at, s.title,
                       snippet(messages_fts, 0, ?, ?, '…', {words}) AS snippet
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN sessions s ON s.id = m.session_id
                WHERE messages_fts MATCH ? AND m.session_id IS NOT ?
                ORDER BY messages_fts.rank, m.id DESC
                LIMIT ?
                """,
                (MARK_START, MARK_END, query, exclude_session, limit),
            ).fetchall()
        return [
            Match(
                id=row["session_id"],
                title=row["title"] or "",
                date=row["created_at"],
                snippet=row["snippet"],
                message_id=row["id"],
            )
            for row in rows
        ]

    def search_titles(self, text: str, limit: int) -> list[Match]:
        """Return the newest chats whose title contains every word typed."""
        words = re.findall(r"\w+", text.casefold())
        if not words:
            return []
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"{_SESSION_SUMMARY} GROUP BY s.id ORDER BY {_NEWEST_FIRST}"
            ).fetchall()
        found = (self._row_to_session_summary(row) for row in rows)
        return [
            Match(id=item.id, title=item.title or "", date=item.updated_at, snippet="")
            for item in found
            if all(word in (item.title or "").casefold() for word in words)
        ][:limit]

    def search_memories(self, query: str, limit: int) -> list[Match]:
        """Return the saved memories that best match an FTS5 query, in full."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT m.id, m.created_at, highlight(memories_fts, 0, ?, ?) AS snippet
                FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid
                WHERE memories_fts MATCH ? ORDER BY memories_fts.rank, m.id DESC LIMIT ?
                """,
                (MARK_START, MARK_END, query, limit),
            ).fetchall()
        return [
            Match(id=str(row["id"]), date=row["created_at"], snippet=row["snippet"])
            for row in rows
        ]

    def get_messages_around(self, session_id: str, message_id: int) -> list[dict[str, Any]]:
        """Return a message with the one before and the one after it."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, role, content FROM messages WHERE id IN (
                    (SELECT MAX(id) FROM messages WHERE session_id = ?1 AND id < ?2),
                    ?2,
                    (SELECT MIN(id) FROM messages WHERE session_id = ?1 AND id > ?2)
                ) ORDER BY id
                """,
                (session_id, message_id),
            ).fetchall()
        return [dict(row) for row in rows]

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

    def get_kv(self, key: str) -> str | None:
        """Return a stored key-value string from kv_state, or None if missing."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM kv_state WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return str(row["value"])

    def set_kv(self, key: str, value: str | None) -> None:
        """Set or delete a key-value entry in kv_state."""
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            if value is None:
                conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
            else:
                conn.execute(
                    """
                    INSERT INTO kv_state (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, now),
                )

    @staticmethod
    def _row_to_coding_job(row: sqlite3.Row) -> CodingJobRecord:
        return CodingJobRecord(
            id=str(row["id"]),
            agent=str(row["agent"]),
            mode=str(row["mode"]),
            project_path=str(row["project_path"]),
            prompt=str(row["prompt"]),
            status=str(row["status"]),
            cli_session_id=row["cli_session_id"],
            rex_session_id=row["rex_session_id"],
            rex_block_id=row["rex_block_id"],
            output=str(row["output"] or ""),
            error=str(row["error"] or ""),
            exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            steps=json.loads(row["steps"] or "[]"),
            work_copy=json.loads(row["work_copy"] or "null"),
            snapshot=str(row["snapshot"]),
            tests=json.loads(row["tests"] or "null"),
            outcome=str(row["outcome"]),
            request=json.loads(row["request"] or "null"),
        )

    def create_coding_job(
        self,
        *,
        agent: str,
        mode: str,
        project_path: str,
        prompt: str,
        status: str = "running",
        cli_session_id: str | None = None,
        rex_session_id: str | None = None,
        rex_block_id: str | None = None,
        job_id: str | None = None,
    ) -> CodingJobRecord:
        """Insert a new coding job record and return it."""
        now = _utc_now_iso()
        assigned_id = job_id or f"job_{uuid.uuid4().hex[:12]}"
        started_at = now if status == "running" else None
        record = CodingJobRecord(
            id=assigned_id,
            agent=agent,
            mode=mode,
            project_path=project_path,
            prompt=prompt,
            status=status,
            cli_session_id=cli_session_id,
            rex_session_id=rex_session_id,
            rex_block_id=rex_block_id,
            output="",
            error="",
            exit_code=None,
            created_at=now,
            started_at=started_at,
            finished_at=None,
        )
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO coding_jobs (
                    id, agent, mode, project_path, prompt, status,
                    cli_session_id, rex_session_id, rex_block_id,
                    output, error, exit_code, created_at, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.agent,
                    record.mode,
                    record.project_path,
                    record.prompt,
                    record.status,
                    record.cli_session_id,
                    record.rex_session_id,
                    record.rex_block_id,
                    record.output,
                    record.error,
                    record.exit_code,
                    record.created_at,
                    record.started_at,
                    record.finished_at,
                ),
            )
        return record

    def update_coding_job(self, job_id: str, **fields: Any) -> CodingJobRecord | None:
        """Update allowed fields on a coding job and return the updated record."""
        updates = {k: v for k, v in fields.items() if k in _CODING_JOB_UPDATABLE_FIELDS}
        if not updates:
            return self.get_coding_job(job_id)
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        values = [
            json.dumps(value, ensure_ascii=False) if key in _CODING_JOB_JSON else value
            for key, value in updates.items()
        ]
        values.append(job_id)
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                f"UPDATE coding_jobs SET {set_clause} WHERE id = ?",
                values,
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM coding_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return self._row_to_coding_job(row) if row is not None else None

    def get_coding_job(self, job_id: str) -> CodingJobRecord | None:
        """Fetch a single coding job by ID, or None if not found."""
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM coding_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return self._row_to_coding_job(row) if row is not None else None

    def list_coding_jobs(self, limit: int = 30) -> list[CodingJobRecord]:
        """Return the newest coding jobs, and older ones whose copy still waits for a choice."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM coding_jobs
                WHERE work_copy NOT IN ('', 'null') OR id IN (
                    SELECT id FROM coding_jobs ORDER BY created_at DESC, rowid DESC LIMIT ?
                )
                ORDER BY created_at DESC, rowid DESC
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_coding_job(row) for row in rows]

    def mark_orphaned_coding_jobs_failed(self) -> int:
        """Mark any jobs left in running/queued state from a prior process as failed."""
        now = _utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE coding_jobs
                SET status = 'failed',
                    request = '',
                    error = CASE
                        WHEN error = '' THEN 'Sidecar restarted while job was running.'
                        ELSE error
                    END,
                    finished_at = COALESCE(finished_at, ?)
                WHERE status IN ('running', 'queued')
                """,
                (now,),
            )
            return int(cursor.rowcount)
