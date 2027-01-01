"""Searching earlier chats, notes and memories, for Alfred and for the HUD."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alfred.brain.memory import MemoryStore
from alfred.brain.search import MARK_END, MARK_START, Match, build_query, search_notes
from alfred.config import Settings
from alfred.tools.approvals import PRIVATE
from alfred.tools.registry import Tool, current_call
from alfred.tools.safety import SafetyGuard, SafetyTier

MAX_RESULTS = 8
MAX_RESULT_CHARS = 6_000
# A chat result is the matching message with the ones around it, each shortened.
_MAX_NEIGHBOR_CHARS = 300
_SNIPPET_WORDS = 64
# More than are shown, because several may be from one chat.
_HUD_MESSAGES = 200
_HUD_RESULTS = 20


def list_notes(settings: Settings, guard: SafetyGuard) -> list[Path]:
    """Return the note files Alfred may read."""
    folder = settings.notes_dir
    if not folder.is_dir():
        return []
    return [
        path
        for path in sorted(folder.glob("*.md"))
        if path.is_file()
        and path.resolve().is_relative_to(folder.resolve())
        and guard.check_path_access(path)[0]
    ]


def search_all(
    text: str, *, settings: Settings, memory: MemoryStore, guard: SafetyGuard
) -> dict[str, list[Match]]:
    """Search as the user types, with at most one result for each chat."""
    query = build_query(text, partial=True)
    if not query:
        return {"chats": [], "memories": [], "notes": []}
    chats = {item.id: item for item in memory.search_titles(text, _HUD_RESULTS)}
    for item in memory.search_messages(query, _HUD_MESSAGES):
        known = chats.setdefault(item.id, item)
        if not known.snippet:
            known.snippet = item.snippet
    for session_id, item in chats.items():
        if not item.title and (summary := memory.get_session(session_id)):
            item.title = summary.title or ""
    return {
        "chats": list(chats.values())[:_HUD_RESULTS],
        "memories": memory.search_memories(query, _HUD_RESULTS),
        "notes": search_notes(list_notes(settings, guard), query, _HUD_RESULTS),
    }


def _plain(snippet: str) -> str:
    return snippet.replace(MARK_START, "").replace(MARK_END, "")


class HistoryToolProvider:
    """Provides the tool that looks things up in earlier chats, notes and memories."""

    def __init__(self, settings: Settings, memory: MemoryStore, guard: SafetyGuard) -> None:
        self.settings = settings
        self.memory = memory
        self.guard = guard

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="search_history",
                description=(
                    "Search the user's earlier chats with you, their notes and saved memories, "
                    "for things said or saved before this chat. Say which chat or note an answer "
                    "came from. If nothing is found, try other words once."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "A few key words. Matches words, not meaning.",
                        },
                        "where": {
                            "type": "string",
                            "enum": ["chats", "notes", "memories"],
                            "description": "Search only these. Leave out to search everything.",
                        },
                    },
                    "required": ["query"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._search,
                # Chats are deleted one at a time, so their text isn't copied into others.
                keep_result=False,
                summary_builder=lambda args: f"Search history for '{args.get('query', '')}'",
            ),
        ]

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args["query"])
        where = args.get("where")
        session_id = current_call.get().session_id
        results: list[dict[str, str]] = []
        labels: frozenset[str] = frozenset()
        # Every word first. Any word only if that finds nothing.
        for any_word in (False, True):
            query = build_query(text, any_word=any_word)
            if not query:
                return {"error": "The query must contain a word."}
            results, labels = self._collect(query, where, session_id)
            if results:
                break
        if not results:
            return {"results": [], "note": "Nothing was found. Tell the user if other words fail."}
        if session_id is not None and labels:
            # Before the results are returned, so they can't arrive in a chat that isn't marked.
            self.memory.add_data_labels(session_id, labels)
        return {"results": results}

    def _collect(
        self, query: str, where: str | None, session_id: str | None
    ) -> tuple[list[dict[str, str]], frozenset[str]]:
        """Return results within the size limit, and the marks of the data in them."""
        found: list[tuple[dict[str, str], frozenset[str]]] = []
        if where in (None, "memories"):
            private = {str(fact.id) for fact in self.memory.list_memories() if fact.private}
            found += [
                (
                    {
                        "from": "memory",
                        "id": item.id,
                        "date": item.date[:10],
                        "text": _plain(item.snippet),
                    },
                    # Others can be in every prompt already, so they bring no new marks.
                    frozenset({PRIVATE}) if item.id in private else frozenset(),
                )
                for item in self.memory.search_memories(query, MAX_RESULTS)
            ]
        if where in (None, "notes"):
            notes = search_notes(
                list_notes(self.settings, self.guard), query, MAX_RESULTS, words=_SNIPPET_WORDS
            )
            found += [
                (
                    {
                        "from": "note",
                        "title": Path(item.id).stem,
                        "date": item.date[:10],
                        "text": _plain(item.snippet),
                    },
                    frozenset({PRIVATE}),
                )
                for item in notes
            ]
        if where in (None, "chats"):
            found += self._chats(query, session_id)

        # The best few of each kind, so that one kind can't crowd out the others.
        kinds = ("chat", "note", "memory")
        queues = [[pair for pair in found if pair[0]["from"] == kind] for kind in kinds]
        results: list[dict[str, str]] = []
        labels: frozenset[str] = frozenset()
        used = 0
        while any(queues) and len(results) < MAX_RESULTS:
            for queue in queues:
                if not queue or len(results) >= MAX_RESULTS:
                    continue
                result, marks = queue.pop(0)
                size = sum(len(value) for value in result.values())
                if used + size > MAX_RESULT_CHARS:
                    continue
                used += size
                results.append(result)
                labels |= marks
        return results, labels

    def _chats(
        self, query: str, session_id: str | None
    ) -> list[tuple[dict[str, str], frozenset[str]]]:
        found: list[tuple[dict[str, str], frozenset[str]]] = []
        shown: set[int] = set()
        matches = self.memory.search_messages(
            query, MAX_RESULTS * 3, exclude_session=session_id, words=_SNIPPET_WORDS
        )
        for item in matches:
            if item.message_id in shown or len(found) == MAX_RESULTS:
                continue
            lines = []
            for message in self.memory.get_messages_around(item.id, item.message_id):
                shown.add(message["id"])
                text = " ".join(message["content"].split())
                if message["id"] == item.message_id:
                    text = " ".join(_plain(item.snippet).split())
                elif len(text) > _MAX_NEIGHBOR_CHARS:
                    text = text[:_MAX_NEIGHBOR_CHARS] + "…"
                speaker = "User" if message["role"] == "user" else "You"
                lines.append(f"{speaker}: {text}")
            summary = self.memory.get_session(item.id)
            found.append(
                (
                    {
                        "from": "chat",
                        "title": (summary.title if summary else None) or "Untitled chat",
                        "date": item.date[:10],
                        "text": "\n".join(lines),
                    },
                    self.memory.get_data_labels(item.id) | {PRIVATE},
                )
            )
        return found
