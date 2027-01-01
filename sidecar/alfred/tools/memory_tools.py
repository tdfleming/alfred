"""Persistent memory tools exposing MemoryStore to the Agent."""

from __future__ import annotations

from typing import Any

from alfred.brain.memory import MemoryStore
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier


class MemoryToolProvider:
    """Provides safe tools to save, list, and delete persistent user memories."""

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="remember_fact",
                description=(
                    "Save a persistent fact about the user or their preferences. Call this whenever "
                    "the user asks you to remember something; nothing is remembered otherwise."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Concise fact to remember across sessions.",
                        }
                    },
                    "required": ["content"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._remember_fact,
                summary_builder=lambda args: f"Remember fact ({len(str(args.get('content', '')))} chars)",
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
                summary_builder=lambda args: f"Forget memory fact #{args.get('fact_id')}",
            ),
        ]

    def _remember_fact(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = args.get("content")
        if not isinstance(raw, str) or not raw.strip():
            return {"error": "content must be a non-empty string."}
        fact = self.memory.add_memory(raw)
        return fact.model_dump()

    def _list_memories(self, _args: dict[str, Any]) -> dict[str, Any]:
        facts = self.memory.list_memories()
        return {"memories": [fact.model_dump() for fact in facts]}

    def _forget_fact(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_id = args.get("fact_id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            return {"error": "fact_id must be an integer."}
        deleted = self.memory.delete_memory(raw_id)
        return {"fact_id": raw_id, "deleted": deleted}
