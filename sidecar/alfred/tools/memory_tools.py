"""Persistent memory tools exposing MemoryStore to the Agent."""

from __future__ import annotations

import re
from typing import Any

from alfred.brain.memory import MemoryStore
from alfred.tools.approvals import PRIVATE
from alfred.tools.registry import Tool, current_call
from alfred.tools.safety import SafetyTier

MAX_MEMORY_CHARS = 1_000

# Words a memory may add to what the user said. None of them can change its meaning much:
# "not", names and numbers are left out on purpose.
_JOINING_WORDS = frozenset(
    "a an and are as at be been for from has have he her his in is it its of on or she that the "
    "their them they this to user was were which who whose will with".split()
)


def _words(text: str) -> set[str]:
    """Return the words of a text, treating "like" and "likes" as the same."""
    # The "s" left over from "user's" becomes empty, and is not a word.
    # "I don't" and "the user doesn't" mean the same.
    plain = text.casefold().replace("does", "do")
    return {word.removesuffix("s") for word in re.findall(r"\w+", plain)} - {""}


def in_users_words(content: str, user_text: str) -> bool:
    """Return whether a memory says only what the user's own message said."""
    joining = {word.removesuffix("s") for word in _JOINING_WORDS}
    said = _words(content) - joining
    return bool(said) and said <= _words(user_text)


class MemoryToolProvider:
    """Provides tools to save, correct, list, and delete persistent user memories."""

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="remember_fact",
                description=(
                    "Save a persistent fact about the user or their preferences. Call this whenever "
                    "the user asks you to remember something; nothing is remembered otherwise. Keep "
                    "to the user's own words. If a saved memory is now out of date, replace it."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Concise fact to remember across sessions.",
                        },
                        "replaces": {
                            "type": "integer",
                            "description": "ID of the memory this corrects or updates.",
                        },
                    },
                    "required": ["content"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._remember_fact,
                asks_after_outside=lambda args, text: not in_users_words(
                    str(args.get("content", "")), text
                ),
                summary_builder=self._remember_summary,
            ),
            Tool(
                name="list_memories",
                description="List all stored persistent memory facts.",
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.SAFE,
                handler=self._list_memories,
                summary_builder=lambda _args: "List persistent memories",
            ),
            Tool(
                name="forget_fact",
                description="Delete a persistent memory fact by its numeric ID.",
                parameters={
                    "type": "object",
                    "properties": {
                        "fact_id": {
                            "type": "integer",
                            "description": "ID of the memory fact to remove.",
                        }
                    },
                    "required": ["fact_id"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._forget_fact,
                asks_after_outside=lambda _args, _text: True,
                summary_builder=lambda args: f"Forget: {self._text_of(args.get('fact_id'))}",
            ),
        ]

    def _text_of(self, fact_id: Any) -> str:
        fact = self.memory.get_memory(fact_id) if isinstance(fact_id, int) else None
        return f"\u201c{fact.content}\u201d" if fact else f"memory #{fact_id}"

    def _remember_summary(self, args: dict[str, Any]) -> str:
        new = f"Remember: \u201c{args.get('content', '')}\u201d"
        if args.get("replaces") is None:
            return new
        return f"{new} instead of {self._text_of(args['replaces'])}"

    def _remember_fact(self, args: dict[str, Any]) -> dict[str, Any]:
        content = str(args["content"]).strip()
        if not content or len(content) > MAX_MEMORY_CHARS:
            return {"error": f"content must have 1 to {MAX_MEMORY_CHARS} characters."}
        call = current_call.get()
        labels = self.memory.get_data_labels(call.session_id) if call.session_id else frozenset()
        private = PRIVATE in labels and not in_users_words(content, call.user_text)

        old_id = args.get("replaces")
        result: dict[str, Any]
        if old_id is None:
            fact = self.memory.add_memory(content, session_id=call.session_id, private=private)
            result = {"id": fact.id, "content": fact.content}
        else:
            old = self.memory.get_memory(old_id)
            if old is None:
                return {"error": f"There is no memory {old_id}. Leave out `replaces` to add one."}
            fact = self.memory.update_memory(
                old.id,
                content=content,
                session_id=call.session_id,
                private=old.private or private,
            )
            if fact is None:
                return {"error": f"Memory {old_id} was just deleted."}
            result = {"id": fact.id, "content": fact.content, "replaced": old.content}
        if fact.private:
            result["note"] = "Saved as private, so it is found only by searching."
        return result

    def _list_memories(self, _args: dict[str, Any]) -> dict[str, Any]:
        facts = self.memory.list_memories()
        session_id = current_call.get().session_id
        if session_id is not None and any(fact.private for fact in facts):
            # Before they are returned, so they can't arrive in a chat that isn't marked.
            self.memory.add_data_labels(session_id, frozenset({PRIVATE}))
        return {
            "memories": [
                {"id": fact.id, "content": fact.content, "date": fact.created_at[:10]}
                for fact in facts
            ]
        }

    def _forget_fact(self, args: dict[str, Any]) -> dict[str, Any]:
        deleted = self.memory.delete_memory(args["fact_id"])
        return {"fact_id": args["fact_id"], "deleted": deleted}
