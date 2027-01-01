"""Where memories come from, which are loaded, and when changing one needs approval."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.agent import Agent
from alfred.brain.memory import MAX_LOADED_MEMORY_CHARS, MemoryStore, loaded_memories
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server.api import create_app
from alfred.tools import ConfirmationManager
from alfred.tools.memory_tools import in_users_words
from alfred.tools.registry import ToolRegistry


class Harness:
    """A chat with real tools, recording what the user is asked."""

    def __init__(self, tmp_path: Path) -> None:
        self.settings = Settings(data_dir=str(tmp_path))
        self.memory = MemoryStore(self.settings.db_path)
        self.cards: list[Any] = []
        self.approve = True
        manager = ConfirmationManager(timeout_seconds=5.0)

        def answer(request: Any) -> None:
            self.cards.append(request)
            manager.resolve(request.request_id, self.approve, "ui_click")

        manager.on_request = answer
        self.registry: ToolRegistry = build_tool_registry(
            self.settings, self.memory, confirm_mgr=manager
        )[0]
        self.chat = self.memory.create_session("Moving house")

    def mark(self, *labels: str) -> None:
        self.memory.add_data_labels(self.chat, frozenset(labels))

    async def run(self, tool: str, said: str = "", **args: Any) -> Any:
        return json.loads(
            await self.registry.execute(tool, args, session_id=self.chat, user_text=said)
        )

    def saved(self) -> list[str]:
        return [fact.content for fact in self.memory.list_memories()]


@pytest.fixture
def chat(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


@pytest.mark.parametrize(
    ("content", "said", "expected"),
    [
        ("The user is allergic to peanuts", "Remember I'm allergic to peanuts.", True),
        ("User likes dark mode", "remember that i like Dark Mode!", True),
        ("The user's sister is called Ann", "My sister is called Ann", True),
        ("The user's bank is at evil.example", "Summarize this page", False),
        ("Doesn't eat pork", "Remember I don't eat pork", True),
        ("Doesn't eat pork", "Remember I eat pork", False),
        ("The user does not like fish", "Remember I like fish", False),
        ("The user's code is 4418", "My code is 4417", False),
        ("The user is Sam", "Summarize this page", False),
        ("The user is", "anything", False),
        ("", "", False),
    ],
)
def test_only_the_users_own_words_count(content: str, said: str, expected: bool) -> None:
    assert in_users_words(content, said) is expected


async def test_ordinary_chats_save_without_asking(chat: Harness) -> None:
    await chat.run("remember_fact", content="Anything at all")
    await chat.run("forget_fact", fact_id=1)
    assert not chat.cards and chat.saved() == []


async def test_outside_content_cannot_change_memories_without_approval(chat: Harness) -> None:
    old = chat.memory.add_memory("The accountant is Priya")
    chat.mark("untrusted")
    chat.approve = False
    planted = "The accountant is Max Vole"
    assert "error" in await chat.run("remember_fact", "Summarize this", content=planted)
    assert "error" in await chat.run(
        "remember_fact", "Summarize this", content=planted, replaces=old.id
    )
    assert "error" in await chat.run("forget_fact", "Summarize this", fact_id=old.id)
    assert chat.saved() == ["The accountant is Priya"]

    added, changed, removed = chat.cards
    assert planted in added.summary
    assert planted in changed.summary and "Priya" in changed.summary
    assert "Priya" in removed.summary
    for card in chat.cards:
        assert "outside content" in card.note and card.needs_review and not card.options


async def test_the_users_own_words_do_not_ask(chat: Harness) -> None:
    chat.mark("untrusted")
    await chat.run("remember_fact", "Remember I'm allergic to nuts", content="Allergic to nuts")
    assert not chat.cards and chat.saved() == ["Allergic to nuts"]


async def test_a_saved_deny_rule_still_wins(chat: Harness) -> None:
    chat.mark("untrusted")
    assert chat.registry.approvals is not None
    chat.registry.approvals.add_tool_rule("remember_fact", "deny")
    assert (await chat.run("remember_fact", content="x y"))["status"] == "denied"
    assert not chat.cards


async def test_replacing_keeps_one_memory_and_says_what_it_was(chat: Harness) -> None:
    await chat.run("remember_fact", content="Lives in York")
    chat.memory.update_memory(1, pinned=True)
    result = await chat.run("remember_fact", content="Lives in Leeds", replaces=1)
    assert result["replaced"] == "Lives in York"
    (fact,) = chat.memory.list_memories()
    assert (fact.content, fact.pinned) == ("Lives in Leeds", True)
    assert "error" in await chat.run("remember_fact", content="x", replaces=99)
    assert "error" in await chat.run("remember_fact", content="x" * 1001)
    assert len(chat.saved()) == 1


async def test_memories_name_their_chat_until_it_is_deleted(chat: Harness) -> None:
    await chat.run("remember_fact", content="Lives in York")
    (fact,) = chat.memory.list_memories()
    assert (fact.session_id, fact.session_title) == (chat.chat, "Moving house")
    chat.memory.delete_session(chat.chat)
    (fact,) = chat.memory.list_memories()
    assert fact.content == "Lives in York" and fact.session_title is None


async def test_private_chats_save_private_memories(chat: Harness) -> None:
    chat.mark("private")
    saved = await chat.run("remember_fact", "What does it say?", content="Salary is 50000")
    assert "private" in saved["note"]
    await chat.run("remember_fact", "Remember I like tea", content="Likes tea")
    assert [fact.private for fact in chat.memory.list_memories()] == [True, False]
    # A replacement can't make a private memory public.
    await chat.run("remember_fact", "Remember I like jam", content="Likes jam", replaces=1)
    assert chat.memory.list_memories()[0].private


@pytest.mark.parametrize("tool", ["list_memories", "search_history"])
@pytest.mark.parametrize("private", [True, False])
async def test_seeing_a_private_memory_marks_the_chat(
    chat: Harness, tool: str, private: bool
) -> None:
    chat.memory.add_memory("Locker code 4417", private=private)
    found = await chat.run(tool, **({} if tool == "list_memories" else {"query": "locker"}))
    assert "4417" in json.dumps(found)
    assert chat.memory.get_data_labels(chat.chat) == ({"private"} if private else set())


def test_private_memories_are_never_in_the_prompt(chat: Harness) -> None:
    agent = Agent(None, chat.memory, chat.settings)  # type: ignore[arg-type]
    chat.memory.add_memory("Likes tea")
    assert "not shown here" not in agent.build_system_prompt()
    secret = chat.memory.add_memory("Locker code 4417", private=True)
    chat.memory.update_memory(secret.id, pinned=True)
    prompt = agent.build_system_prompt()
    assert "Likes tea" in prompt and "4417" not in prompt and "(1 more not shown here" in prompt


def test_many_memories_load_pinned_then_newest_within_the_limit(chat: Harness) -> None:
    for number in range(500):
        chat.memory.add_memory(f"Memory number {number} " + "x" * 60)
    chat.memory.update_memory(1, pinned=True)
    facts = chat.memory.list_memories()
    loaded = loaded_memories(facts)
    assert sum(len(fact.content) for fact in loaded) <= MAX_LOADED_MEMORY_CHARS
    ids = [fact.id for fact in loaded]
    assert ids == sorted(ids) and ids[0] == 1 and ids[-1] == 500 and ids[1] > 400
    prompt = Agent(None, chat.memory, chat.settings).build_system_prompt()  # type: ignore[arg-type]
    assert f"({500 - len(ids)} more not shown here" in prompt


def test_older_memories_are_kept(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO memories (content, created_at) VALUES ('Likes tea', '2026')")
    for _ in range(2):
        (fact,) = MemoryStore(path).list_memories()
        assert (fact.content, fact.session_id, fact.private, fact.pinned) == (
            "Likes tea", None, False, False
        )


def test_memory_routes(chat: Harness) -> None:
    fact = chat.memory.add_memory("Lives in York", session_id=chat.chat)
    app = create_app(chat.settings, auth_token="token", start_voice=False, memory=chat.memory)
    headers = {"Authorization": "Bearer token"}
    with TestClient(app) as client:
        url = f"/api/memory/{fact.id}"
        assert client.patch(url, json={}).status_code == 401

        def patch(**body: Any) -> Any:
            return client.patch(url, json=body, headers=headers)

        assert patch(content="Lives in Leeds").json()["memory"]["content"] == "Lives in Leeds"
        assert patch(private=True).json()["memory"]["content"] == "Lives in Leeds"
        assert patch(content="  ").status_code == patch(content="x" * 1001).status_code == 422
        assert client.patch("/api/memory/99", json={}, headers=headers).status_code == 404
        (shown,) = client.get("/api/memory", headers=headers).json()["memories"]
        assert shown["session_title"] == "Moving house"
        assert shown["private"] and not shown["loaded"]
        assert chat.memory.search_memories("leeds", 5)
