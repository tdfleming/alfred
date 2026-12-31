"""Tests for Splash client, effort routing, and Agent turn loop."""

from __future__ import annotations

import asyncio
import base64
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

        async def execute(self, _name: str, _args: dict[str, Any]) -> str:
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

        async def execute(self, name: str, args: dict[str, Any]) -> str:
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
