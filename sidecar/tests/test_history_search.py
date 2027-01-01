"""Searching earlier chats, notes and memories, and the marks that come with the results."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.memory import MemoryStore
from alfred.brain.search import build_query
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server import session_routes
from alfred.server.api import create_app
from alfred.tools import history
from alfred.tools.registry import ToolRegistry


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=str(tmp_path))


@pytest.fixture
def memory(settings: Settings) -> MemoryStore:
    return MemoryStore(settings.db_path)


@pytest.fixture
def registry(settings: Settings, memory: MemoryStore) -> ToolRegistry:
    return build_tool_registry(settings, memory)[0]


def _chat(memory: MemoryStore, *messages: str, labels: tuple[str, ...] = ()) -> str:
    """Save a chat whose messages alternate between the user and Alfred."""
    session = memory.create_session()
    for index, text in enumerate(messages):
        memory.append_message(session, "assistant" if index % 2 else "user", text)
    memory.add_data_labels(session, frozenset(labels))
    return session


def _note(settings: Settings, name: str, text: str) -> Path:
    settings.notes_dir.mkdir(exist_ok=True)
    path = settings.notes_dir / name
    path.write_text(text)
    return path


async def _search(registry: ToolRegistry, session: str | None = None, **args: Any) -> Any:
    return json.loads(await registry.execute("search_history", args, session_id=session))


async def test_finds_chats_notes_and_memories(
    registry: ToolRegistry, memory: MemoryStore, settings: Settings
) -> None:
    _chat(memory, "Which one is quieter?", "The Corvo heat pump.", "Let's buy it.")
    _note(settings, "House-plans.md", "Pumps need a clear wall.")
    memory.add_memory("The user wants a heat pump")

    found = (await _search(registry, query="pump"))["results"]
    assert [item["from"] for item in found] == ["chat", "note", "memory"]
    # A decision comes with its question, and the chat is named by its title.
    assert found[0]["text"] == (
        "User: Which one is quieter?\nYou: The Corvo heat pump.\nUser: Let's buy it."
    )
    assert found[0]["title"] == "Which one is quieter?"
    assert found[1]["title"] == "House-plans"

    only = (await _search(registry, query="pump", where="notes"))["results"]
    assert [item["from"] for item in only] == ["note"]


async def test_any_word_is_tried_only_if_all_words_find_nothing(
    registry: ToolRegistry, memory: MemoryStore
) -> None:
    _chat(memory, "red kettle")
    _chat(memory, "blue kettle")
    assert len((await _search(registry, query="red kettle"))["results"]) == 1
    assert len((await _search(registry, query="green kettle"))["results"]) == 2
    assert (await _search(registry, query="zebra"))["results"] == []
    assert "error" in await _search(registry, query="?!")


async def test_the_current_chat_and_overlapping_matches_are_left_out(
    registry: ToolRegistry, memory: MemoryStore
) -> None:
    current = _chat(memory, "kettle here")
    _chat(memory, "kettle one", "kettle two", "kettle three")
    found = (await _search(registry, current, query="kettle"))["results"]
    assert "kettle here" not in json.dumps(found)
    assert json.dumps(found).count("kettle two") <= 2 and len(found) <= 2


async def test_results_are_limited_in_size(registry: ToolRegistry, memory: MemoryStore) -> None:
    for _ in range(20):
        _chat(memory, "before " * 500, "kettle " + "word " * 2000, "after " * 500)
    found = (await _search(registry, query="kettle"))["results"]
    assert 0 < len(found) <= history.MAX_RESULTS
    assert sum(len(item["text"]) for item in found) <= history.MAX_RESULT_CHARS


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("plain chat", {"private"}),
        ("mail chat", {"private", "untrusted"}),
        ("note", {"private"}),
        ("memory", set()),
        ("nothing", set()),
    ],
)
async def test_results_bring_their_marks(
    registry: ToolRegistry, memory: MemoryStore, settings: Settings, source: str, expected: set[str]
) -> None:
    if source == "plain chat":
        _chat(memory, "kettle")
    elif source == "mail chat":
        _chat(memory, "kettle", labels=("private", "untrusted"))
    elif source == "note":
        _note(settings, "a.md", "kettle")
    elif source == "memory":
        memory.add_memory("kettle")
    current = memory.create_session()
    await _search(registry, current, query="kettle")
    assert memory.get_data_labels(current) == expected


async def test_no_results_if_the_chat_cannot_be_marked(
    registry: ToolRegistry, memory: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _chat(memory, "secret kettle")

    def fail(*_args: Any) -> None:
        raise sqlite3.OperationalError("disk is full")

    monkeypatch.setattr(memory, "add_data_labels", fail)
    found = await _search(registry, memory.create_session(), query="kettle")
    assert "error" in found and "secret" not in json.dumps(found)


async def test_deleted_and_changed_content_cannot_be_found(
    registry: ToolRegistry, memory: MemoryStore, settings: Settings
) -> None:
    chat = _chat(memory, "kettle")
    fact = memory.add_memory("kettle fact")
    note = _note(settings, "a.md", "kettle note")
    assert len((await _search(registry, query="kettle"))["results"]) == 3
    memory.delete_session(chat)
    memory.delete_memory(fact.id)
    note.write_text("teapot")
    assert (await _search(registry, query="kettle"))["results"] == []
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES ('integrity-check')")


async def test_notes_outside_the_folder_are_not_read(
    registry: ToolRegistry, settings: Settings, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("kettle")
    _note(settings, "ok.md", "teapot")
    (settings.notes_dir / "link.md").symlink_to(outside)
    assert (await _search(registry, query="kettle"))["results"] == []


def test_existing_chats_are_indexed_once(settings: Settings, memory: MemoryStore) -> None:
    _chat(memory, "old kettle")
    memory.add_memory("old teapot")
    with sqlite3.connect(settings.db_path) as conn:
        # As it was before search existed.
        names = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
        for (name,) in names:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE messages_fts")
        conn.execute("DROP TABLE memories_fts")
        conn.execute("ALTER TABLE sessions DROP COLUMN pinned")
    for _ in range(2):
        store = MemoryStore(settings.db_path)
        assert len(store.search_messages("kettle", 5)) == 1
        assert len(store.search_memories("teapot", 5)) == 1


@pytest.mark.parametrize("text", ['"', "a AND (", "NEAR(", "content:x", "-x *", "kettle; DROP"])
def test_typed_text_is_never_query_syntax(memory: MemoryStore, text: str) -> None:
    query = build_query(text, partial=True)
    if query:
        memory.search_messages(query, 5)


def test_pinned_chats_come_first_but_are_not_the_latest(memory: MemoryStore) -> None:
    old = _chat(memory, "old")
    time.sleep(0.002)
    new = _chat(memory, "new")
    assert memory.update_session(old, pinned=True)
    assert [item.id for item in memory.list_sessions()] == [old, new]
    assert memory.get_latest_session_id() == new
    memory.update_session(old, title="Renamed")
    memory.append_message(old, "user", "another message")
    renamed = memory.get_session(old)
    assert renamed is not None and renamed.title == "Renamed" and renamed.pinned


def test_search_and_chat_routes(
    settings: Settings, memory: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = _chat(memory, "a heat pump", "pump pump")
    titled = _chat(memory, "hello")
    _note(settings, "My pump.md", "quote $900")
    app = create_app(settings, auth_token="token", start_voice=False, memory=memory)
    headers = {"Authorization": "Bearer token"}
    with TestClient(app) as client:
        for method, path in (("GET", "/api/search?q=x"), ("PATCH", f"/api/sessions/{chat}"),
                             ("POST", "/api/notes/open")):
            assert client.request(method, path, json={}).status_code == 401

        def patch(session: str, **body: Any) -> Any:
            return client.patch(f"/api/sessions/{session}", json=body, headers=headers)

        assert patch(titled, title="  Pump shopping ").json()["session"]["title"] == "Pump shopping"
        assert patch(titled, pinned=True).json()["session"]["title"] == "Pump shopping"
        assert patch(titled, title="   ").status_code == 422
        assert patch("none", title="x").status_code == 404

        # The last word may be unfinished. Chats are found by name, and listed once.
        found = client.get("/api/search", params={"q": "pum"}, headers=headers).json()
        assert [item["id"] for item in found["chats"]] == [titled, chat]
        assert "\x02pump\x03" in found["chats"][1]["snippet"]
        assert found["notes"][0]["id"] == "My pump.md"
        assert memory.get_data_labels(chat) == frozenset()
        assert client.get("/api/search?q=", headers=headers).json()["chats"] == []

        opened: list[str] = []

        class Done:
            async def wait(self) -> int:
                return 0

        async def run(*args: str, **_kwargs: Any) -> Done:
            opened.append(args[-1])
            return Done()

        monkeypatch.setattr(session_routes.asyncio, "create_subprocess_exec", run)

        def open_note(name: str) -> int:
            return client.post("/api/notes/open", json={"name": name}, headers=headers).status_code

        assert open_note("../settings.json") == open_note("none.md") == 404
        assert open_note("My pump.md") == 200
        assert opened == [str(settings.notes_dir / "My pump.md")]


def test_searching_many_messages_is_fast(memory: MemoryStore, settings: Settings) -> None:
    session = memory.create_session()
    with sqlite3.connect(settings.db_path) as conn:
        conn.executemany(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, 'user', ?, '')",
            ((session, f"message {n} about pumps and {n % 97} other things") for n in range(10_000)),
        )
    start = time.monotonic()
    assert len(memory.search_messages(build_query("pump other"), 200)) == 200
    assert time.monotonic() - start < 0.5
    print(f"{(time.monotonic() - start) * 1000:.0f} ms")
