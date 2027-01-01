"""Full-text search over saved chats and memories, and over the notes folder."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel

# Around matching words in a snippet, for the HUD to highlight. Never part of normal text.
MARK_START, MARK_END = "\x02", "\x03"

_TOKENIZER = "porter unicode61 remove_diacritics 2"
_MAX_NOTE_BYTES = 1_000_000
_MAX_WORDS = 20


class Match(BaseModel):
    """One search result. `id` is a chat, a memory or a note's file name."""

    id: str
    title: str = ""
    date: str
    snippet: str
    # Only for chats: the matching message.
    message_id: int = 0


def build_query(text: str, *, any_word: bool = False, partial: bool = False) -> str:
    """Turn what someone typed into an FTS5 query, or "" if it has no words.

    Every word is quoted, so nothing typed is treated as query syntax. With `partial`, the last
    word may be unfinished.
    """
    words = [f'"{word}"' for word in re.findall(r"\w+", text)[:_MAX_WORDS]]
    if words and partial:
        words[-1] += "*"
    return (" OR " if any_word else " ").join(words)


def create_indexes(conn: sqlite3.Connection) -> None:
    """Add search indexes that SQLite keeps up to date, filling them the first time."""
    for table in ("messages", "memories"):
        index = f"{table}_fts"
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (index,)).fetchone()
        if exists:
            continue
        conn.execute(
            f"CREATE VIRTUAL TABLE {index} USING fts5(content, content='{table}', "
            f"content_rowid='id', tokenize='{_TOKENIZER}')"
        )
        remove = f"INSERT INTO {index}({index}, rowid, content) VALUES ('delete', old.id, old.content);"
        add = f"INSERT INTO {index}(rowid, content) VALUES (new.id, new.content);"
        for event, actions in (("INSERT", add), ("DELETE", remove), ("UPDATE", remove + add)):
            conn.execute(
                f"CREATE TRIGGER {index}_{event.lower()} AFTER {event} ON {table} "
                f"BEGIN {actions} END"
            )
        conn.execute(f"INSERT INTO {index}({index}) VALUES ('rebuild')")


def search_notes(paths: Iterable[Path], query: str, limit: int, *, words: int = 24) -> list[Match]:
    """Search note files as they are now, by name and content."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(
            "CREATE VIRTUAL TABLE notes USING fts5(name, content, date UNINDEXED, file UNINDEXED, "
            f"tokenize='{_TOKENIZER}')"
        )
        for path in paths:
            try:
                info = path.stat()
                if info.st_size > _MAX_NOTE_BYTES:
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            conn.execute(
                "INSERT INTO notes VALUES (?, ?, ?, ?)",
                (path.stem.replace("-", " "), content, iso_date(info.st_mtime), path.name),
            )
        rows = conn.execute(
            f"SELECT file, name, date, snippet(notes, 1, ?, ?, '…', {words}) FROM notes "
            "WHERE notes MATCH ? ORDER BY bm25(notes, 3.0, 1.0) LIMIT ?",
            (MARK_START, MARK_END, query, limit),
        ).fetchall()
    return [Match(id=row[0], title=row[1], date=row[2], snippet=row[3]) for row in rows]


def rank_passages(passages: list[tuple[str, str]], text: str) -> list[int]:
    """Return the positions of passages, given as (file name, text), from best match to worst.

    Passages with every word come first, then those with any.
    """
    order: list[int] = []
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"CREATE VIRTUAL TABLE p USING fts5(name, content, tokenize='{_TOKENIZER}')")
        conn.executemany(
            "INSERT INTO p(rowid, name, content) VALUES (?, ?, ?)",
            ((number, name, content) for number, (name, content) in enumerate(passages)),
        )
        for any_word in (False, True):
            if query := build_query(text, any_word=any_word):
                rows = conn.execute(
                    "SELECT rowid FROM p WHERE p MATCH ? ORDER BY bm25(p, 2.0, 1.0), rowid", (query,)
                )
                order += [row[0] for row in rows]
    return list(dict.fromkeys(order))


def iso_date(timestamp: float) -> str:
    """Format a file time like the dates in the database."""
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")
