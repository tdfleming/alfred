"""Tests for Splash client, effort routing, and Agent turn loop."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alfred.brain.agent import Agent, resolve_effort
from alfred.brain.client import ChatChunk, SplashClient, SplashStatus, ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.config import Settings


class _FakeStreamingClient:
    """Fake SplashClient for testing Agent without network calls."""

    def __init__(self, chunks: list[ChatChunk]) -> None:
        self._chunks = chunks
        self.calls: list[dict[str, Any]] = []

    async def check_health(self) -> SplashStatus:
        return SplashStatus(
            online=True,
            model="Qwen4-35B-A3B",
            vision=True,
            reasoning_efforts=["low", "high", "xhigh"],
        )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        effort: str = "low",
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        self.calls.append(
            {
                "messages": messages,
                "effort": effort,
                "tools": tools,
                "cancel_event": cancel_event,
            }
        )
        for chunk in self._chunks:
            if cancel_event is not None and cancel_event.is_set():
                break
            yield chunk


def test_effort_router_uses_low_for_voice_and_high_for_deep_prompts() -> None:
    assert resolve_effort("auto", "What time is it?", "voice") == "low"
    assert resolve_effort("auto", "Set volume to 50 percent", "voice") == "low"
    assert (
        resolve_effort(
            "auto",
            "Write a Python refactor plan for the database layer and add tests",
            "text",
        )
        == "high"
    )
    assert resolve_effort("auto", "Hello Alfred", "text") == "low"
    assert (
        resolve_effort(
            "low",
            "Design a distributed Python microservice architecture",
            "text",
        )
        == "low"
    )
    assert resolve_effort("high", "Hey", "voice") == "high"
    assert resolve_effort("xhigh", "Hey", "voice") == "xhigh"


async def test_agent_injects_memories_streams_and_persists_turn(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)
    memory.add_memory("User prefers uv and pnpm.")
    session_id = memory.create_session(title="Test session")

    fake_client = _FakeStreamingClient(
        [
            ChatChunk(delta_text="Hello ", reasoning_delta="Checking memory. "),
            ChatChunk(delta_text="sir."),
        ]
    )
    agent = Agent(
        client=fake_client,
        memory=memory,
        settings=settings,
        registry=None,
        session_id=session_id,
    )

    deltas: list[str] = []
    reasoning_deltas: list[str] = []

    reply = await agent.run_turn(
        "What package manager do I prefer?",
        input_source="text",
        on_delta=deltas.append,
        on_reasoning_delta=reasoning_deltas.append,
        on_draft_discarded=lambda: None,
    )

    assert reply == "Hello sir."
    assert deltas == ["Hello ", "sir."]
    assert reasoning_deltas == ["Checking memory. "]
    assert len(fake_client.calls) == 1

    sent_messages = fake_client.calls[0]["messages"]
    assert sent_messages[0]["role"] == "system"
    assert "User prefers uv and pnpm." in sent_messages[0]["content"]
    assert sent_messages[-1] == {
        "role": "user",
        "content": "What package manager do I prefer?",
    }

    persisted = memory.get_messages(session_id)
    assert [(m["role"], m["content"]) for m in persisted] == [
        ("user", "What package manager do I prefer?"),
        ("assistant", "Hello sir."),
    ]

    agent.set_effort_mode("high")
    await agent.run_turn("Hi", input_source="voice")
    assert fake_client.calls[1]["effort"] == "high"


async def test_splash_unreachable_returns_graceful_status_and_reply(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    settings.splash.base_url = "http://127.0.0.1:19999/v1"
    settings.splash.timeout_seconds = 1.0

    memory = MemoryStore(settings.db_path)
    client = SplashClient(settings)
    agent = Agent(client=client, memory=memory, settings=settings, registry=None)

    status = await client.check_health()
    assert isinstance(status, SplashStatus)
    assert status.online is False
    assert status.vision is False
    assert status.error

    deltas: list[str] = []
    reply = await agent.run_turn("Hello Alfred", on_delta=deltas.append)
    assert isinstance(reply, str)
    assert reply.strip() != ""
    assert any(word in reply.lower() for word in ("offline", "unreachable", "splash", "connect"))
    assert "".join(deltas) == reply


async def test_splash_client_accumulates_tool_calls_and_formats_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=str(tmp_path))
    client = SplashClient(settings)

    raw_chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="Let me check.",
                        reasoning_content="Need tool.",
                        tool_calls=None,
                    ),
                    finish_reason=None,
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(name="set_vol", arguments='{"level":'),
                            )
                        ],
                    ),
                    finish_reason=None,
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name="ume", arguments=" 50}"),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ]
        ),
    ]

    class _FakeStream:
        def __init__(self, items: list[Any]) -> None:
            self._items = iter(items)
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._items)
            except StopIteration:
                raise StopAsyncIteration

        async def close(self) -> None:
            self.closed = True

    fake_stream = _FakeStream(raw_chunks)
    recorded_creates: list[dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        recorded_creates.append(kwargs)
        if kwargs.get("stream"):
            return fake_stream
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Button at top right."))]
        )

    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create)

    chunks = [
        c
        async for c in client.stream_chat(
            [{"role": "user", "content": "Set volume"}],
            effort="low",
            tools=[{"type": "function", "function": {"name": "set_volume"}}],
        )
    ]

    assert fake_stream.closed is True
    assert recorded_creates[0]["extra_body"] == {"reasoning_effort": "low"}
    assert chunks[0] == ChatChunk(delta_text="Let me check.", reasoning_delta="Need tool.")
    assert chunks[-1].tool_calls == [
        ToolCallRequest(id="call_1", name="set_volume", arguments_json='{"level": 50}')
    ]

    jpeg_bytes = b"\xff\xd8\xff\xe0fake-jpeg"
    vision_reply = await client.complete_vision("Where is the button?", [jpeg_bytes], effort="low")
    assert vision_reply == "Button at top right."
    vision_msg = recorded_creates[1]["messages"][-1]
    assert vision_msg["content"][0] == {"type": "text", "text": "Where is the button?"}
    expected_url = f"data:image/jpeg;base64,{base64.b64encode(jpeg_bytes).decode('ascii')}"
    assert vision_msg["content"][1] == {
        "type": "image_url",
        "image_url": {"url": expected_url},
    }


async def test_agent_concurrent_turns_track_independent_cancel_state(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)

    tool_started = asyncio.Event()
    tool_cancelled = asyncio.Event()

    class _SlowToolRegistry:
        def openai_schemas(self) -> list[dict[str, Any]]:
            return [{"type": "function", "function": {"name": "slow_tool"}}]

        async def execute(self, _name: str, _args: dict[str, Any], **_kwargs: Any) -> str:
            tool_started.set()
            try:
                await asyncio.sleep(10.0)
                return "done"
            except asyncio.CancelledError:
                tool_cancelled.set()
                raise

    class _ToolThenReplyClient:
        def __init__(self) -> None:
            self.call_count = 0

        async def stream_chat(
            self,
            _messages: list[dict[str, Any]],
            *,
            effort: str = "low",
            tools: list[dict[str, Any]] | None = None,
            cancel_event: asyncio.Event | None = None,
        ):
            self.call_count += 1
            if self.call_count == 1:
                yield ChatChunk(
                    tool_calls=[
                        ToolCallRequest(id="tc1", name="slow_tool", arguments_json="{}")
                    ]
                )
            else:
                yield ChatChunk(delta_text="Unexpected reply")

    client = _ToolThenReplyClient()
    agent = Agent(
        client=client,  # type: ignore[arg-type]
        memory=memory,
        settings=settings,
        registry=_SlowToolRegistry(),
    )

    turn1 = asyncio.create_task(agent.run_turn("first turn"))
    await asyncio.wait_for(tool_started.wait(), timeout=2.0)

    turn2 = asyncio.create_task(agent.run_turn("second turn"))
    await asyncio.sleep(0.02)

    assert len(agent._active_turns) == 2
    events = [t.cancel_event for t in agent._active_turns.values()]
    assert events[0] is not events[1]
    assert not any(ev.is_set() for ev in events)

    agent.cancel()
    res1, res2 = await asyncio.wait_for(asyncio.gather(turn1, turn2), timeout=2.0)

    assert res1 == ""
    assert res2 == ""
    assert tool_cancelled.is_set()
    assert all(ev.is_set() for ev in events)
    assert client.call_count == 1
    assert len(agent._active_turns) == 0


async def test_agent_concurrent_turns_serialize_history_without_clobbering(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    class _OrderedClient:
        def __init__(self) -> None:
            self.seen_user_history: list[list[str]] = []

        async def stream_chat(
            self,
            messages: list[dict[str, Any]],
            *,
            effort: str = "low",
            tools: list[dict[str, Any]] | None = None,
            cancel_event: asyncio.Event | None = None,
        ):
            user_msgs = [m["content"] for m in messages if m["role"] == "user"]
            self.seen_user_history.append(user_msgs)
            if len(self.seen_user_history) == 1:
                first_entered.set()
                await release_first.wait()
                yield ChatChunk(delta_text="Reply 1")
            else:
                yield ChatChunk(delta_text="Reply 2")

    client = _OrderedClient()
    agent = Agent(client=client, memory=memory, settings=settings)  # type: ignore[arg-type]

    turn1 = asyncio.create_task(agent.run_turn("One"))
    await asyncio.wait_for(first_entered.wait(), timeout=2.0)
    turn2 = asyncio.create_task(agent.run_turn("Two"))
    await asyncio.sleep(0.02)
    release_first.set()

    assert await asyncio.wait_for(turn1, timeout=2.0) == "Reply 1"
    assert await asyncio.wait_for(turn2, timeout=2.0) == "Reply 2"
    assert client.seen_user_history == [["One"], ["One", "Two"]]
    assert len(agent._active_turns) == 0


async def test_match_direct_window_mode_and_agent_fast_path(tmp_path: Path) -> None:
    import json

    from alfred.brain.agent import match_direct_window_mode

    assert match_direct_window_mode("Switch to orb view.") == "orb"
    assert match_direct_window_mode("Hey Alfred, please collapse to the orb now!") == "orb"
    assert match_direct_window_mode("go back to orb") == "orb"
    assert match_direct_window_mode("hide the HUD") == "orb"
    assert match_direct_window_mode("Open the HUD") == "hud"
    assert match_direct_window_mode("Switch to HUD view please.") == "hud"
    assert match_direct_window_mode("expand the full hud") == "hud"
    assert match_direct_window_mode("Check my email and switch to orb") is None
    assert match_direct_window_mode("What is the HUD?") is None

    class _FailIfCalledClient:
        async def stream_chat(self, *args, **kwargs):
            raise AssertionError("stream_chat must not be called for direct window mode commands")
            yield  # pragma: no cover

    class _FakeRegistry:
        def __init__(self, ok: bool = True) -> None:
            self.tools = {"set_window_mode": object()}
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.ok = ok

        async def execute(self, name: str, args: dict[str, Any], **_kwargs: Any) -> str:
            self.calls.append((name, args))
            if self.ok:
                return json.dumps({"ok": True, "mode": args["mode"]})
            return json.dumps({"error": "Alfred desktop UI is not connected."})

    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)
    registry = _FakeRegistry(ok=True)
    agent = Agent(
        client=_FailIfCalledClient(),  # type: ignore[arg-type]
        memory=memory,
        settings=settings,
        registry=registry,
    )

    deltas: list[str] = []
    tool_calls: list[str] = []
    reply_orb = await agent.run_turn(
        "Switch to orb view.",
        input_source="voice",
        on_delta=deltas.append,
        on_tool_call=lambda tc: tool_calls.append(tc.name),
    )
    assert reply_orb == "Switched to orb view."
    assert registry.calls == [("set_window_mode", {"mode": "orb"})]
    assert tool_calls == ["set_window_mode"]
    assert deltas == ["Switched to orb view."]

    reply_hud = await agent.run_turn("Open the HUD please")
    assert reply_hud == "Switched to HUD view."
    assert registry.calls[-1] == ("set_window_mode", {"mode": "hud"})

    registry.ok = False
    reply_fail = await agent.run_turn("Go to orb")
    assert "Couldn't switch view:" in reply_fail


class _ScriptedClient:
    """Fake SplashClient that plays back one scripted list of chunks per completion."""

    def __init__(self, *rounds: list[ChatChunk] | Exception) -> None:
        self._rounds = list(rounds)
        self.requests: list[list[dict[str, Any]]] = []

    async def stream_chat(self, messages: list[dict[str, Any]], **_kwargs: Any):
        self.requests.append(json.loads(json.dumps(messages)))
        item = self._rounds.pop(0)
        if isinstance(item, Exception):
            raise item
        for chunk in item:
            yield chunk


class _ScriptedRegistry:
    def __init__(self, *outputs: Any) -> None:
        self._outputs = list(outputs)
        self.calls: list[str] = []
        self.context: list[tuple[str | None, str]] = []

    def openai_schemas(self) -> list[dict[str, Any]]:
        return []

    async def execute(
        self, name: str, _args: dict[str, Any], *, session_id: str | None, user_text: str
    ) -> str:
        self.calls.append(name)
        self.context.append((session_id, user_text))
        return json.dumps(self._outputs.pop(0))


def _call(arguments: str = "{}", name: str = "send_email", **kwargs: Any) -> ChatChunk:
    return ChatChunk(
        tool_calls=[ToolCallRequest(id="c1", name=name, arguments_json=arguments)], **kwargs
    )


def _scripted_agent(tmp_path: Path, client: _ScriptedClient, registry: Any) -> Agent:
    settings = Settings(data_dir=str(tmp_path))
    return Agent(
        client=client,  # type: ignore[arg-type]
        memory=MemoryStore(settings.db_path),
        settings=settings,
        registry=registry,
    )


@pytest.mark.parametrize("can_withdraw", [True, False])
async def test_claims_made_before_a_tool_call_are_not_part_of_the_answer(
    tmp_path: Path, can_withdraw: bool
) -> None:
    client = _ScriptedClient(
        [ChatChunk(delta_text="Done, email sent."), _call()],
        [ChatChunk(delta_text="Sorry, "), ChatChunk(delta_text="it failed.")],
    )
    agent = _scripted_agent(tmp_path, client, _ScriptedRegistry({"error": "offline"}))
    events: list[str] = []

    reply = await agent.run_turn(
        "Email Sam",
        on_delta=events.append,
        on_tool_call=lambda tc: events.append(f"<{tc.name}>"),
        on_draft_discarded=(lambda: events.append("<withdrawn>")) if can_withdraw else None,
    )

    assert reply == "Sorry, it failed."
    if can_withdraw:
        assert events == [
            "Done, email sent.", "<withdrawn>", "<send_email>", "Sorry, ", "it failed.",
        ]
    else:  # speech: the claim must never be delivered at all
        assert events == ["<send_email>", "Sorry, it failed."]
    assert agent.session_id is not None
    assert agent.memory.get_messages(agent.session_id)[-1]["content"] == "Sorry, it failed."


async def test_tool_calls_carry_their_chat_and_message(tmp_path: Path) -> None:
    """Approvals for one chat, and links the user typed, depend on this."""
    registry = _ScriptedRegistry({"ok": True})
    client = _ScriptedClient([_call()], [ChatChunk(delta_text="Done.")])
    agent = _scripted_agent(tmp_path, client, registry)
    chat = agent.memory.create_session()
    await agent.run_turn("Go", session_id=chat)
    assert registry.context == [(chat, "Go")]


async def test_reasoning_is_returned_within_the_turn(tmp_path: Path) -> None:
    client = _ScriptedClient(
        [ChatChunk(reasoning_delta="First look "), ChatChunk(reasoning_delta="it up."), _call()],
        [ChatChunk(delta_text="Found it.")],
    )
    agent = _scripted_agent(tmp_path, client, _ScriptedRegistry({"ok": True}))
    await agent.run_turn("Find it")
    assistant = client.requests[1][-2]
    assert assistant["tool_calls"][0]["id"] == "c1"
    assert assistant["reasoning_content"] == "First look it up."


async def test_later_turns_see_what_tools_actually_did(tmp_path: Path) -> None:
    from alfred.tools.safety import SafetyGuard

    client = _ScriptedClient(
        [_call(json.dumps({"to": "sam", "body": "x" * 900, "api_key": "hunter2"}))],
        [_call(name="read_file")],
        [ChatChunk(delta_text="All set.")],
        [ChatChunk(delta_text="It failed.")],
    )
    registry = _ScriptedRegistry(
        {"error": "offline", "status": "denied"},
        {"content": "API_KEY=sk-proj-1234567890abcdefghij " + "y" * 900},
    )
    registry.safety_guard = SafetyGuard(Settings())  # type: ignore[attr-defined]
    agent = _scripted_agent(tmp_path, client, registry)
    await agent.run_turn("Email Sam")
    await agent.run_turn("Did it send?")

    replayed = client.requests[-1][1:]
    assert [m["role"] for m in replayed] == [
        "user", "assistant", "tool", "assistant", "tool", "assistant", "user",
    ]
    call = replayed[1]["tool_calls"][0]
    args = json.loads(call["function"]["arguments"])
    assert call["function"]["name"] == "send_email"
    assert args["to"] == "sam" and args["api_key"] == "[REDACTED]" and len(args["body"]) < 250
    assert replayed[2]["tool_call_id"] == call["id"] != replayed[4]["tool_call_id"]
    assert json.loads(replayed[2]["content"])["status"] == "denied"
    assert json.loads(replayed[4]["content"])["status"] == "ok"
    assert "sk-proj-" not in replayed[4]["content"] and len(replayed[4]["content"]) < 700
    assert replayed[5]["content"] == "All set."
    # The chat history API is unchanged.
    assert "tool_records" not in agent.memory.get_messages(agent.session_id or "")[-1]


async def test_cancelled_tool_is_remembered(tmp_path: Path) -> None:
    started = asyncio.Event()

    class _HangingRegistry(_ScriptedRegistry):
        async def execute(self, name: str, args: dict[str, Any], **_kwargs: Any) -> str:
            started.set()
            await asyncio.sleep(10)
            return "{}"

    client = _ScriptedClient([_call()], [ChatChunk(delta_text="It was stopped.")])
    agent = _scripted_agent(tmp_path, client, _HangingRegistry())
    turn = asyncio.create_task(agent.run_turn("Email Sam"))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    agent.cancel()
    turn.cancel()  # the server's emergency stop does both
    await asyncio.wait({turn}, timeout=2.0)

    await agent.run_turn("Did it send?")
    tool_msg = next(m for m in client.requests[-1] if m["role"] == "tool")
    assert json.loads(tool_msg["content"])["status"] == "cancelled"


async def test_empty_completion_is_retried_once_then_explained(tmp_path: Path) -> None:
    from alfred.brain.agent import EMPTY_REPLY

    thinking_only = [ChatChunk(reasoning_delta="Hmm"), ChatChunk(finish_reason="stop")]
    recovered = _ScriptedClient([_call()], thinking_only, [ChatChunk(delta_text="Here you go.")])
    registry = _ScriptedRegistry({"ok": True})
    agent = _scripted_agent(tmp_path / "a", recovered, registry)
    assert await agent.run_turn("Go") == "Here you go."
    assert registry.calls == ["send_email"]  # the retry must not repeat the tool

    stuck = _ScriptedClient(thinking_only, thinking_only)
    deltas: list[str] = []
    agent = _scripted_agent(tmp_path / "b", stuck, _ScriptedRegistry())
    assert await agent.run_turn("Go", on_delta=deltas.append) == EMPTY_REPLY
    assert deltas == [EMPTY_REPLY]


async def test_output_and_round_limits_are_explained(tmp_path: Path) -> None:
    from alfred.brain.agent import CUT_OFF_NOTICE, OUTPUT_LIMIT_REPLY, ROUND_LIMIT_REPLY

    # A call cut off by the output limit may lack arguments, so it must not run.
    registry = _ScriptedRegistry()
    client = _ScriptedClient([_call(finish_reason="length")])
    agent = _scripted_agent(tmp_path / "a", client, registry)
    assert await agent.run_turn("Go") == OUTPUT_LIMIT_REPLY
    assert registry.calls == []

    client = _ScriptedClient([ChatChunk(delta_text="Once upon"), ChatChunk(finish_reason="length")])
    agent = _scripted_agent(tmp_path / "b", client, _ScriptedRegistry())
    assert await agent.run_turn("Go") == f"Once upon\n{CUT_OFF_NOTICE}"

    rounds = Agent.MAX_TOOL_ROUNDS
    client = _ScriptedClient(*[[_call()] for _ in range(rounds)])
    agent = _scripted_agent(tmp_path / "c", client, _ScriptedRegistry(*[{"ok": True}] * rounds))
    assert await agent.run_turn("Go") == ROUND_LIMIT_REPLY


async def test_connection_loss_after_tools_ran_is_not_reported_as_offline(tmp_path: Path) -> None:
    from alfred.brain.agent import INTERRUPTED_NOTICE

    client = _ScriptedClient([_call()], OSError("gone"))
    agent = _scripted_agent(tmp_path, client, _ScriptedRegistry({"ok": True}))
    assert await agent.run_turn("Email Sam") == INTERRUPTED_NOTICE


def test_memory_store_adds_tool_records_to_existing_database(tmp_path: Path) -> None:
    db = tmp_path / "alfred.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
            );
            INSERT INTO messages (session_id, role, content, created_at)
            VALUES ('s1', 'user', 'old', '2026-12-30T00:00:00Z');
            """
        )
    MemoryStore(db)
    store = MemoryStore(db)  # upgrading twice is harmless
    store.append_message("s1", "assistant", "new", tool_records=[{"name": "t"}])
    messages = store.get_messages("s1", include_tool_records=True)
    assert [(m["content"], m["tool_records"]) for m in messages] == [
        ("old", []),
        ("new", [{"name": "t"}]),
    ]


async def test_spoken_requests_ask_for_a_short_answer_without_saving_the_note(
    tmp_path: Path,
) -> None:
    client = _ScriptedClient([ChatChunk(delta_text="Warm.")], [ChatChunk(delta_text="Yes.")])
    agent = _scripted_agent(tmp_path, client, _ScriptedRegistry())
    await agent.run_turn("How is it?", input_source="voice")
    await agent.run_turn("Sure?")
    spoken, typed = client.requests
    assert spoken[-1]["content"].startswith("How is it?\n\n(Spoken request:")
    assert [m["content"] for m in typed[1:]] == ["How is it?", "Warm.", "Sure?"]


async def test_rules_apply_whatever_the_persona(tmp_path: Path) -> None:
    client = _ScriptedClient([ChatChunk(delta_text="Arr.")])
    agent = _scripted_agent(tmp_path, client, _ScriptedRegistry())
    agent.settings.persona = "You are a pirate."
    await agent.run_turn("Hi")
    system = client.requests[0][0]["content"]
    assert system.startswith("You are a pirate.")
    assert "only by calling tools" in system


class _RegistryWithTools(_ScriptedRegistry):
    def openai_schemas(self) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": "write_note"}}]


@pytest.mark.parametrize("can_withdraw", [True, False])
async def test_claiming_an_action_without_a_tool_is_caught(
    tmp_path: Path, can_withdraw: bool
) -> None:
    client = _ScriptedClient(
        [ChatChunk(delta_text="Saved the note.")],
        [_call(name="write_note")],
        [ChatChunk(delta_text="Saved it.")],
    )
    registry = _RegistryWithTools({"ok": True})
    agent = _scripted_agent(tmp_path, client, registry)
    events: list[str] = []
    reply = await agent.run_turn(
        "Save a note",
        on_delta=events.append,
        on_draft_discarded=(lambda: events.append("<withdrawn>")) if can_withdraw else None,
    )
    assert reply == "Saved it."
    assert registry.calls == ["write_note"]
    shown = ["Saved the note.", "<withdrawn>", "Saved it."] if can_withdraw else ["Saved it."]
    assert events == shown
    # The check is not part of the saved chat.
    saved = [m["content"] for m in agent.memory.get_messages(agent.session_id or "")]
    assert saved == ["Save a note", "Saved it."]


async def test_the_claim_check_happens_once_and_only_when_needed(tmp_path: Path) -> None:
    client = _ScriptedClient(
        [ChatChunk(delta_text="Done already.")],
        [ChatChunk(delta_text="Noted, as before.")],
        [ChatChunk(delta_text="Canberra.")],
    )
    agent = _scripted_agent(tmp_path, client, _RegistryWithTools())
    assert await agent.run_turn("Is it done?") == "Noted, as before."
    assert await agent.run_turn("Capital of Australia?") == "Canberra."
    assert len(client.requests) == 3
