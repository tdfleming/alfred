"""What a chat shows about the tools behind each reply, while it happens and when reopened."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from alfred.brain.agent import Agent, _replay_history
from alfred.brain.client import ChatChunk, ToolCallRequest
from alfred.brain.history import select_history
from alfred.brain.memory import MemoryStore
from alfred.brain.steps import approval
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.tools.approvals import ApprovalScope
from alfred.tools.outgoing import OutgoingMessage, MessageField
from alfred.tools.registry import Preview, Tool
from alfred.tools.safety import ConfirmationManager, ConfirmRequest, SafetyTier

_ANY = {"type": "object", "properties": {}, "additionalProperties": True}


class Setup:
    """A real agent and registry, with a model that makes one call and then answers."""

    def __init__(self, folder: Path) -> None:
        self.settings = Settings(data_dir=str(folder))
        self.memory = MemoryStore(self.settings.db_path)
        self.approve = True
        self.edits: dict[str, str] | None = None
        self.choice: str | None = None
        self.wait = 0.0
        manager = ConfirmationManager(timeout_seconds=5.0)

        async def answer(card: ConfirmRequest) -> None:
            await asyncio.sleep(self.wait)
            manager.resolve(card.request_id, self.approve, "ui_click", self.choice, edits=self.edits)

        manager.on_request = answer
        self.registry, _ = build_tool_registry(self.settings, self.memory, confirm_mgr=manager)
        self.call = ToolCallRequest(id="c1", name="demo", arguments_json="{}")
        self.agent = Agent(self, self.memory, self.settings, registry=self.registry)  # type: ignore[arg-type]
        self.live: list[dict[str, Any]] = []
        self.used = False

    async def stream_chat(self, _messages: Any, **_more: Any) -> Any:
        self.used = not self.used
        if self.used:
            yield ChatChunk(tool_calls=[self.call])
        else:
            yield ChatChunk(delta_text="There it is.", finish_reason="stop")

    def add(self, **changes: Any) -> None:
        self.registry.unregister_tool("demo")
        self.registry.register_tool(Tool(**{
            "name": "demo", "description": "Demo", "parameters": _ANY, "allow_unknown_args": True,
            "safety_tier": SafetyTier.SAFE, "handler": lambda args: {"ok": True, "got": args},
            "summary_builder": lambda args: f"Demo for {args.get('to', 'nobody')}", **changes,
        }))

    async def step(self, **args: Any) -> dict[str, Any]:
        """Run a turn, and return its step as the reopened chat shows it."""
        self.live.clear()
        self.call = ToolCallRequest(id="c1", name="demo", arguments_json=json.dumps(args))
        await self.agent.run_turn("Do it", on_step=self.live.append)
        saved = self.memory.get_messages(str(self.agent.session_id), include_steps=True)[-1]["steps"]
        assert len(saved) == 1
        # It looks the same live and later.
        assert [{**self.live[0], "id": ""}] == [{**saved[0], "id": ""}]
        return dict(saved[0])

    def told(self) -> list[dict[str, Any]]:
        """Return what the model is told about the last turn later on."""
        saved = self.memory.get_messages(str(self.agent.session_id), include_tool_records=True)
        return _replay_history(saved[-1:])


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


@pytest.mark.parametrize(("decision", "expected"), [
    ("auto_allowed", ""), ("blocked", ""), ("invalid_arguments", ""), ("", ""),
    ("approved:ui_click", "user"), ("approved:voice:always", "user"),
    ("approved:ui_click:edited", "user_changed"), ("approved:rule:3", "rule"),
    ("approved:chat_rule", "chat"), ("denied:rule:3", "rule"), ("denied:ui_click", "user"),
    ("denied:target_changed", "changed"),
])
def test_who_decided(decision: str, expected: str) -> None:
    assert approval(decision) == expected


async def test_a_step_that_simply_ran(setup: Setup) -> None:
    setup.add()
    step = await setup.step(to="Sam")
    assert (step["name"], step["summary"], step["status"]) == ("demo", "Demo for Sam", "ok")
    assert step["approval"] == "" and step["kept"] and step["arguments"] == {"to": "Sam"}
    assert step["duration_ms"] is not None and "got" in step["result"]


async def test_steps_that_did_not_work(setup: Setup) -> None:
    setup.add(handler=lambda _args: {"error": "No."})
    assert (await setup.step())["status"] == "error"
    setup.add(pre_check=lambda _args: "Not that one.")
    step = await setup.step(to="Sam")
    assert (step["status"], step["summary"], step["duration_ms"]) == (
        "blocked", "Demo for Sam (blocked: Not that one.)", None)
    setup.add(parameters={"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]},
              allow_unknown_args=False)
    assert (await setup.step())["status"] == "invalid_arguments"


async def test_who_allowed_it(setup: Setup) -> None:
    scope = ApprovalScope("demo", "x", "use the demo")
    setup.add(safety_tier=SafetyTier.CONFIRM, approval_scope=lambda _args: scope)
    setup.wait = 0.3
    step = await setup.step(to="Sam")
    assert step["approval"] == "user"
    # The time the user took is not the tool's.
    assert step["duration_ms"] < 200
    setup.choice = "chat"
    await setup.step(to="Sam")
    assert (await setup.step(to="Sam"))["approval"] == "chat"
    setup.registry.approvals.add_tool_rule("demo", "deny")  # type: ignore[union-attr]
    step = await setup.step(to="Sam")
    assert (step["status"], step["approval"]) == ("denied", "rule")


async def test_a_step_the_user_declined(setup: Setup) -> None:
    setup.add(safety_tier=SafetyTier.CONFIRM)
    setup.approve = False
    step = await setup.step(to="Sam")
    assert (step["status"], step["approval"], step["summary"]) == ("denied", "user", "Demo for Sam")
    assert step["duration_ms"] is None


@pytest.mark.parametrize("keep", [True, False])
async def test_shows_what_the_user_changed(setup: Setup, keep: bool) -> None:
    async def preview(args: dict[str, Any]) -> Preview:
        field = MessageField(key="to", label="To", kind="line", value=args["to"], editable=True)
        return Preview(OutgoingMessage(kind="form", headline="Demo", fields=[field]),
                       lambda edits: {**args, **edits})

    got: list[dict[str, Any]] = []
    setup.add(safety_tier=SafetyTier.CONFIRM, preview=preview, keep_result=keep,
              handler=lambda args: got.append(args) or {"ok": True})
    setup.edits = {"to": "Dana"}
    step = await setup.step(to="Sam")
    assert got == [{"to": "Dana"}]
    assert step["arguments"] == {"to": "Dana"} and step["summary"] == "Demo for Dana"
    assert step["approval"] == "user_changed" and step["kept"] is keep
    # Alfred is told the same later in the chat.
    told = json.dumps(setup.told())
    assert "Dana" in told and "Sam" not in told and "changed" in told
    assert setup.memory.list_actions(1)[0].summary == "Demo for Dana"


async def test_secrets_are_not_shown(setup: Setup) -> None:
    setup.add(handler=lambda args: {"ok": True, "to": args["to"]})
    secret = "sk-proj-1234567890abcdef1234567890"
    step = await setup.step(to=secret, password="hunter2")
    assert secret not in json.dumps(step) and "hunter2" not in json.dumps(step)
    call = ToolCallRequest(id="c", name="demo", arguments_json=json.dumps({"to": secret}))
    assert secret not in setup.agent.describe_call(call)


async def test_a_stopped_step_is_kept(setup: Setup) -> None:
    started = asyncio.Event()

    async def slow(_args: dict[str, Any]) -> None:
        started.set()
        await asyncio.sleep(30)

    setup.add(handler=slow)
    setup.call = ToolCallRequest(id="c1", name="demo", arguments_json='{"to": "Sam"}')
    turn = asyncio.create_task(setup.agent.run_turn("Do it"))
    await started.wait()
    setup.agent.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    step = setup.memory.get_messages(str(setup.agent.session_id), include_steps=True)[-1]["steps"][0]
    assert (step["status"], step["summary"]) == ("cancelled", "Demo for Sam (cancelled)")


def test_older_chats_still_open(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "alfred.db")
    chat = memory.create_session()
    old = {"name": "read_file", "arguments": {"path": "a"}, "status": "ok", "result": "text"}
    memory.append_message(chat, "assistant", "Here", tool_records=[old, {"name": "odd"}])
    memory.append_message(chat, "assistant", "Hello")
    first, second = memory.get_messages(chat, include_steps=True)
    assert [step["name"] for step in first["steps"]] == ["read_file", "odd"]
    assert first["steps"][0]["summary"] == "" and first["steps"][0]["duration_ms"] is None
    assert "steps" not in second and "steps" not in memory.get_messages(chat)[0]


def test_what_only_the_window_needs_takes_no_room_from_the_model() -> None:
    record = {"name": "x", "arguments": {}, "status": "ok", "result": "r"}
    chat = [{"role": "user", "content": "a", "id": "1"},
            {"role": "assistant", "content": "b", "id": "2", "tool_records": [record]}] * 3
    long = [dict(m) for m in chat]
    for message in long:
        if "tool_records" in message:
            message["tool_records"] = [{**record, "summary": "s" * 3_000}]
    for budget in (60, 120, 240):
        assert len(select_history(chat, budget)[0]) == len(select_history(long, budget)[0])
    assert "sss" not in json.dumps(_replay_history(long))
