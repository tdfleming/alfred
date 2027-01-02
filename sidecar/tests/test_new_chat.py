"""Starting a new chat by asking for one, spoken or typed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alfred.brain.agent import Agent
from alfred.brain.client import ChatChunk
from alfred.brain.memory import MemoryStore
from alfred.brain.new_chat import match_new_chat
from alfred.config import Settings
from alfred.server.api import create_app


@pytest.mark.parametrize("text", [
    "Start a new chat.", "start new chat", "New chat", "New conversation.", "Start a fresh conversation",
    "Can you start a new chat?", "Could you please open a new conversation for me?",
    "Hey Alfred, start a new chat, please.", "Let's start a new chat.", "Let’s have a new conversation",
    "I want to start a new chat now", "I'd like to start a brand new chat", "Switch to a new chat",
    "Start a new chat, Alfred.", "Start a new chat. Thank you.", "Please begin a new chat session!",
])  # fmt: skip
def test_asking_for_a_new_chat(text: str) -> None:
    assert match_new_chat(text) == ""


@pytest.mark.parametrize(("text", "request_"), [
    ("Start a new chat and check my calendar.", "Check my calendar."),
    ("Start a new chat. What's on my calendar?", "What's on my calendar?"),
    ("new conversation, and then open Safari", "Open Safari"),
    ("Open a new chat then tell me a joke", "Tell me a joke"),
    ("New chat: /research heat pumps", "/research heat pumps"),
])  # fmt: skip
def test_asking_for_something_in_a_new_chat(text: str, request_: str) -> None:
    assert match_new_chat(text) == request_


@pytest.mark.parametrize("text", [
    "How do I start a new chat in Slack?", "Start a new chat in Slack", "Start a new chat with Dana",
    "Don't start a new chat", "I started a new chat yesterday", "Make a new chat app in React",
    "What is a new chat?", "Should I start a new chat?", "Start a new project", "New chatbot ideas",
    "Dana wrote: start a new chat", "Create a new conversational agent", "", "   ",
])  # fmt: skip
def test_other_messages_stay_in_the_chat(text: str) -> None:
    assert match_new_chat(text) is None


class _Model:
    """Answers everything, and keeps what it was sent."""

    def __init__(self) -> None:
        self.sent: list[list[dict[str, Any]]] = []

    async def stream_chat(self, messages: Any, **_: Any) -> Any:
        self.sent.append(messages)
        yield ChatChunk(delta_text="Done.", finish_reason="stop")


def _server(folder: Path) -> tuple[Any, Agent, MemoryStore, _Model, list[tuple[str, dict[str, Any]]]]:
    settings = Settings(data_dir=str(folder))
    memory, model = MemoryStore(settings.db_path), _Model()
    agent = Agent(model, memory, settings)  # type: ignore[arg-type]
    app = create_app(settings, auth_token="t", agent=agent, memory=memory, start_voice=False)
    events: list[tuple[str, dict[str, Any]]] = []

    async def note(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    app.state.runtime.event_bus.broadcast = note  # type: ignore[method-assign]
    return app, agent, memory, model, events


async def _ask(app: Any, text: str, how: str, session_id: str | None) -> None:
    if how == "voice":
        await app.state.runtime.handle_voice_utterance(text)
        return
    with TestClient(app, headers={"Authorization": "Bearer t"}) as client:
        answer = client.post("/api/chat", json={"message": text, "session_id": session_id})
        assert answer.status_code == 200


@pytest.mark.parametrize("how", ["voice", "typed"])
async def test_the_next_message_goes_in_the_new_chat(tmp_path: Path, how: str) -> None:
    app, agent, memory, model, events = _server(tmp_path)
    app.state.runtime.voice_pipeline = _Silent()
    await _ask(app, "Remember the boiler.", how, None)
    old = agent.session_id
    before = memory.get_messages(str(old))

    events.clear()
    await _ask(app, "Start a new chat.", how, old)
    assert len(model.sent) == 1  # The model isn't needed.
    assert agent.session_id is None
    assert memory.get_messages(str(old)) == before
    assert len(memory.list_sessions()) == 1  # Nothing empty is left in the list.
    kinds = [kind for kind, _ in events]
    assert kinds.index("new_chat") < kinds.index("token_delta") < kinds.index("turn_complete")
    assert ("new_chat", {"session_id": None, "request": ""}) in events
    assert all(payload["session_id"] is None for _, payload in events if "session_id" in payload)

    await _ask(app, "Tell me a joke.", how, None)
    assert agent.session_id not in (None, old)
    assert "boiler" not in str(model.sent[-1])


@pytest.mark.parametrize("how", ["voice", "typed"])
async def test_the_rest_of_the_request_is_done_there(tmp_path: Path, how: str) -> None:
    app, agent, memory, model, events = _server(tmp_path)
    app.state.runtime.voice_pipeline = _Silent()
    await _ask(app, "Remember the boiler.", how, None)
    old = agent.session_id
    events.clear()
    await _ask(app, "Start a new chat and tell me a joke.", how, old)
    new = agent.session_id
    assert new not in (None, old)
    assert ("new_chat", {"session_id": new, "request": "Tell me a joke."}) in events
    assert all(payload["session_id"] == new for _, payload in events if "session_id" in payload)
    assert [m["content"] for m in memory.get_messages(str(new))] == ["Tell me a joke.", "Done."]
    assert "boiler" not in str(model.sent[-1])


class _Silent:
    """Stands in for the voice pipeline without sound."""

    state = None
    enabled = True

    async def speak_stream(self, chunks: Any) -> None:
        async for _ in chunks:
            pass
