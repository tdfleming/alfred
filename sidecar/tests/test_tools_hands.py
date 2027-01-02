"""Tests for built-in macOS hands tools, permission diagnostics, and Agent tool loop."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from alfred.brain.agent import Agent
from alfred.brain.client import ChatChunk, LLMStatus, ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.config import Settings, load_settings
from alfred.tools import (
    AuditLogger,
    ConfirmRequest,
    ConfirmationManager,
    SafetyGuard,
    SafetyTier,
    ToolRegistry,
)
from alfred.tools.files import FilesToolProvider
from alfred.tools.input import InputToolProvider
from alfred.tools.memory_tools import MemoryToolProvider
from alfred.tools.off_limits import RunningApp
from alfred.tools.system import PermissionStatus, SystemToolProvider, check_macos_permissions


def _make_settings(tmp_path: Path) -> Settings:
    cfg = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"
    settings = load_settings(cfg)
    settings.data_dir = str(tmp_path / "alfred_data")
    return settings


def _make_harness(
    tmp_path: Path,
    *,
    auto_approve: bool = False,
    confirm_timeout: float = 0.2,
) -> tuple[Settings, MemoryStore, SafetyGuard, ConfirmationManager, list[ConfirmRequest], ToolRegistry]:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    guard = SafetyGuard(settings)
    audit = AuditLogger(settings.actions_log_path, memory, guard)
    seen: list[ConfirmRequest] = []
    mgr_ref: dict[str, ConfirmationManager] = {}

    async def _on_request(req: ConfirmRequest) -> None:
        seen.append(req)
        if auto_approve:
            mgr_ref["mgr"].resolve(req.request_id, True, "test")

    confirm_mgr = ConfirmationManager(timeout_seconds=confirm_timeout, on_request=_on_request)
    mgr_ref["mgr"] = confirm_mgr
    registry = ToolRegistry(guard, confirm_mgr, audit)
    return settings, memory, guard, confirm_mgr, seen, registry


class _SequenceFakeClient:
    """Fake LLMClient emitting a predetermined sequence of round chunk lists."""

    def __init__(self, rounds: list[list[ChatChunk]]) -> None:
        self._rounds = rounds
        self.calls: list[dict[str, Any]] = []

    async def check_health(self) -> LLMStatus:
        return LLMStatus(online=True, model="Qwen4-35B-A3B", vision=True)

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        effort: str = "low",
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        idx = len(self.calls)
        self.calls.append(
            {
                "messages": list(messages),
                "effort": effort,
                "tools": tools,
                "cancel_event": cancel_event,
            }
        )
        chunks = self._rounds[idx] if idx < len(self._rounds) else []
        for chunk in chunks:
            if cancel_event is not None and cancel_event.is_set():
                break
            yield chunk


@pytest.mark.asyncio
async def test_notes_and_file_tools_respect_safety_boundaries(tmp_path: Path) -> None:
    """Notes stay in notes_dir, denied paths/sudo block before confirm, and memories persist."""
    settings, memory, guard, _mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    registry.register_provider(FilesToolProvider(settings, guard))
    registry.register_provider(MemoryToolProvider(memory))

    # write_note requires confirm and writes Markdown inside settings.notes_dir
    write_out = json.loads(
        await registry.execute("write_note", {"title": "Project Plan", "content": "# Plan\nShip it"})
    )
    assert len(seen) == 1
    assert seen[0].tool_name == "write_note"
    note_path = Path(write_out["path"])
    assert note_path.parent == settings.notes_dir.resolve()
    assert note_path.suffix == ".md"
    assert note_path.read_text(encoding="utf-8") == "# Plan\nShip it"

    read_out = json.loads(await registry.execute("read_note", {"title": "Project Plan"}))
    assert read_out["content"] == "# Plan\nShip it"

    # Path traversal in note title must be blocked before confirmation
    seen.clear()
    traversal_write = json.loads(
        await registry.execute("write_note", {"title": "../escape", "content": "nope"})
    )
    assert traversal_write.get("status") == "blocked"
    assert seen == []

    # Symlink inside notes_dir pointing outside notes_dir must be blocked
    outside = tmp_path / "outside.md"
    outside.write_text("secret outside", encoding="utf-8")
    symlink_note = settings.notes_dir / "linked.md"
    symlink_note.symlink_to(outside)
    symlink_read = json.loads(await registry.execute("read_note", {"title": "linked"}))
    assert symlink_read.get("status") == "blocked"

    # read_file / write_file / delete_file respect SafetyGuard denylist BEFORE confirm
    seen.clear()
    blocked_read = json.loads(await registry.execute("read_file", {"path": "~/.ssh/id_rsa"}))
    assert blocked_read.get("status") == "blocked"
    blocked_write = json.loads(
        await registry.execute("write_file", {"path": "~/.ssh/authorized_keys", "content": "bad"})
    )
    assert blocked_write.get("status") == "blocked"
    blocked_delete = json.loads(await registry.execute("delete_file", {"path": "~/.ssh/id_rsa"}))
    assert blocked_delete.get("status") == "blocked"
    assert seen == []

    # Safe file read / write / delete cycle works when approved
    target_file = tmp_path / "scratch.txt"
    json.loads(await registry.execute("write_file", {"path": str(target_file), "content": "hello"}))
    assert json.loads(await registry.execute("read_file", {"path": str(target_file)}))["content"] == "hello"
    del_out = json.loads(await registry.execute("delete_file", {"path": str(target_file)}))
    assert del_out["deleted"] is True
    assert not target_file.exists()
    assert seen[-1].destructive is True

    # run_shell blocks sudo BEFORE confirmation and logs decision=blocked
    seen.clear()
    blocked_shell = json.loads(await registry.execute("run_shell", {"command": "sudo ls"}))
    assert blocked_shell.get("status") == "blocked"
    assert seen == []

    # run_shell runs allowed command and returns stdout/exit_code
    ok_shell = json.loads(await registry.execute("run_shell", {"command": "echo alfred-ok"}))
    assert ok_shell["exit_code"] == 0
    assert "alfred-ok" in ok_shell["stdout"]
    assert seen[-1].destructive is True

    # run_shell enforces timeout
    timeout_shell = json.loads(
        await registry.execute("run_shell", {"command": "sleep 5", "timeout": 0.2})
    )
    assert timeout_shell["timed_out"] is True

    # Memory tools persist and delete
    added = json.loads(await registry.execute("remember_fact", {"content": "User likes dark mode."}))
    assert added["content"] == "User likes dark mode."
    listed = json.loads(await registry.execute("list_memories", {}))
    assert any(item["content"] == "User likes dark mode." for item in listed["memories"])
    forgot = json.loads(await registry.execute("forget_fact", {"fact_id": added["id"]}))
    assert forgot["deleted"] is True
    listed_after = json.loads(await registry.execute("list_memories", {}))
    assert listed_after["memories"] == []

    # Verify audit log recorded blocked decisions
    actions = memory.list_actions(limit=50)
    assert any(a.tool_name == "read_file" and a.decision == "blocked" for a in actions)
    assert any(a.tool_name == "run_shell" and a.decision == "blocked" for a in actions)


@pytest.mark.asyncio
async def test_input_type_text_blocks_credentials_before_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """type_text blocks credentials before confirmation; untrusted AX reports clear error."""
    _settings, memory, guard, _mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    # A stand-in, so the result doesn't depend on the app in front of whoever runs the tests.
    notes = RunningApp(pid=1, name="Notes", bundle="com.apple.Notes")
    apps = types.SimpleNamespace(
        at=lambda _x, _y: [notes],
        front=lambda skip: notes,
        focused_name=lambda _app: ("Body", False),
        bring_to_front=lambda _app: True,
    )
    registry.register_provider(InputToolProvider(guard, apps))  # type: ignore[arg-type]

    secret = "sk-proj-1234567890abcdef1234567890"
    res = json.loads(await registry.execute("type_text", {"text": f"token is {secret}"}))
    assert res.get("status") == "blocked"
    assert seen == []
    assert secret not in settings_log_text(_settings)

    actions = memory.list_actions(limit=10)
    assert actions[0].tool_name == "type_text"
    assert actions[0].decision == "blocked"
    assert actions[0].status == "blocked"

    # Untrusted Accessibility returns clean diagnostic pointing to System Settings
    import alfred.tools.input as input_mod

    monkeypatch.setattr(input_mod, "is_accessibility_trusted", lambda: False)
    for tool_name, payload in [
        ("mouse_click", {"x": 100, "y": 200}),
        ("scroll", {"dy": -50}),
        ("press_shortcut", {"keys": ["command", "c"]}),
        ("type_text", {"text": "hello world"}),
    ]:
        out = json.loads(await registry.execute(tool_name, payload))
        assert out.get("status") == "permission_denied"
        assert "System Settings" in out["error"]
        assert "Accessibility" in out["error"]

    # Trusted Quartz event posting executes cleanly
    posted: list[Any] = []
    fake_quartz = types.SimpleNamespace(
        kCGHIDEventTap=0,
        kCGMouseButtonLeft=0,
        kCGMouseButtonRight=1,
        kCGMouseButtonCenter=2,
        kCGEventLeftMouseDown=1,
        kCGEventLeftMouseUp=2,
        kCGEventRightMouseDown=3,
        kCGEventRightMouseUp=4,
        kCGEventOtherMouseDown=25,
        kCGEventOtherMouseUp=26,
        kCGEventMouseMoved=5,
        kCGMouseEventClickState=1,
        kCGScrollEventUnitPixel=0,
        kCGEventFlagMaskCommand=1 << 20,
        kCGEventFlagMaskShift=1 << 17,
        kCGEventFlagMaskAlternate=1 << 19,
        kCGEventFlagMaskControl=1 << 18,
        CGEventCreateMouseEvent=lambda *a: ("mouse", a),
        CGEventCreateScrollWheelEvent2=lambda *a: ("scroll", a),
        CGEventCreateKeyboardEvent=lambda *a: ["key", a, 0, ""],
        CGEventSetIntegerValueField=lambda ev, f, v: None,
        CGEventSetFlags=lambda ev, flags: ev.__setitem__(2, flags) if isinstance(ev, list) else None,
        CGEventKeyboardSetUnicodeString=lambda ev, length, text: (
            ev.__setitem__(3, text) if isinstance(ev, list) else None
        ),
        CGEventPost=lambda tap, ev: posted.append((tap, ev)),
    )
    monkeypatch.setattr(input_mod, "is_accessibility_trusted", lambda: True)
    monkeypatch.setattr(input_mod, "_load_quartz", lambda: fake_quartz)

    posted.clear()
    click_res = json.loads(await registry.execute("mouse_click", {"x": 120, "y": 240, "clicks": 2}))
    assert click_res["ok"] is True
    assert len(posted) == 4  # 2 down + 2 up

    posted.clear()
    scroll_res = json.loads(await registry.execute("scroll", {"dx": 10, "dy": -30}))
    assert scroll_res["ok"] is True
    assert posted[0][1][0] == "scroll"

    posted.clear()
    key_res = json.loads(await registry.execute("press_shortcut", {"keys": ["command", "c"]}))
    assert key_res["ok"] is True
    assert len(posted) == 2

    posted.clear()
    type_res = json.loads(await registry.execute("type_text", {"text": "hello"}))
    assert type_res["ok"] is True
    assert type_res["length"] == 5
    assert posted[0][1][3] == "hello"


def settings_log_text(settings: Settings) -> str:
    return settings.actions_log_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_system_tools_and_permission_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PermissionStatus and SystemToolProvider enforce safe invocation and confirmations."""
    import alfred.tools.system as system_mod

    # Positional & keyword construction
    p1 = PermissionStatus(True, False, True)
    p2 = PermissionStatus(microphone=True, accessibility=False, screen_recording=True)
    assert p1 == p2

    monkeypatch.setattr(system_mod, "_check_microphone", lambda: True)
    monkeypatch.setattr(system_mod, "_check_accessibility", lambda: False)
    monkeypatch.setattr(system_mod, "_check_screen_recording", lambda: True)
    status = check_macos_permissions()
    assert status == PermissionStatus(True, False, True)

    _settings, _memory, _guard, _mgr, seen, registry = _make_harness(tmp_path, auto_approve=True)
    registry.register_provider(SystemToolProvider())

    commands: list[list[str]] = []

    async def _fake_exec(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, "ok", ""

    monkeypatch.setattr(system_mod, "_run_exec", _fake_exec)

    now = json.loads(await registry.execute("get_time", {}))
    assert "iso" in now

    perms = json.loads(await registry.execute("check_permissions", {}))
    assert perms["accessibility"] is False
    assert any("Accessibility" in step for step in perms["instructions"])

    vol = json.loads(await registry.execute("set_volume", {"level": 140}))
    assert vol["level"] == 100
    assert commands[-1] == ["osascript", "-e", "set volume output volume 100"]

    opened = json.loads(await registry.execute("open_app", {"app_name": "Safari"}))
    assert opened["ok"] is True
    assert commands[-1] == ["open", "-a", "Safari"]

    bad_app = json.loads(await registry.execute("open_app", {"app_name": "-a"}))
    assert "error" in bad_app

    closed = json.loads(await registry.execute("close_app", {"app_name": "Safari"}))
    assert closed["ok"] is True
    assert seen[-1].tool_name == "close_app"
    assert commands[-1][-2:] == ["--", "Safari"]

    bad_url = json.loads(await registry.execute("open_url", {"url": "file:///etc/passwd"}))
    assert "error" in bad_url

    good_url = json.loads(await registry.execute("open_url", {"url": "https://example.com"}))
    assert good_url["ok"] is True
    assert commands[-1] == ["open", "https://example.com"]


@pytest.mark.asyncio
async def test_agent_executes_tool_calls_and_respects_cancel(tmp_path: Path) -> None:
    """Agent executes tool calls via ToolRegistry, enforces max rounds, and cancels cleanly."""
    settings, memory, guard, _mgr, _seen, registry = _make_harness(tmp_path, auto_approve=True)
    registry.register_provider(MemoryToolProvider(memory))

    client = _SequenceFakeClient(
        [
            [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(
                            id="call_1",
                            name="remember_fact",
                            arguments_json='{"content": "Prefers concise answers."}',
                        )
                    ]
                )
            ],
            [ChatChunk(delta_text="I've remembered that.")],
        ]
    )
    agent = Agent(client=client, memory=memory, settings=settings, registry=registry)

    tool_events: list[ToolCallRequest] = []
    reply = await agent.run_turn(
        "Remember that I prefer concise answers.",
        on_tool_call=tool_events.append,
    )

    assert reply == "I've remembered that."
    assert len(tool_events) == 1
    assert tool_events[0].name == "remember_fact"
    assert len(client.calls) == 2
    tool_msgs = [m for m in client.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "call_1"
    assert any(f.content == "Prefers concise answers." for f in memory.list_memories())

    # Max 8 rounds cap
    loop_rounds = [
        [
            ChatChunk(
                tool_calls=[
                    ToolCallRequest(id=f"c_{i}", name="list_memories", arguments_json="{}")
                ]
            )
        ]
        for i in range(12)
    ]
    loop_client = _SequenceFakeClient(loop_rounds)
    loop_agent = Agent(client=loop_client, memory=memory, settings=settings, registry=registry)
    await loop_agent.run_turn("Loop forever")
    assert len(loop_client.calls) == Agent.MAX_TOOL_ROUNDS

    # cancel() aborts an in-flight tool call without launching a second round
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _slow_tool(_args: dict[str, Any]) -> str:
        started.set()
        try:
            await asyncio.sleep(10)
            return "finished"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    from alfred.tools.registry import Tool

    registry.register_tool(
        Tool(
            name="slow_op",
            description="Slow cancellable operation",
            parameters={"type": "object", "properties": {}},
            safety_tier=SafetyTier.SAFE,
            handler=_slow_tool,
        )
    )
    cancel_client = _SequenceFakeClient(
        [
            [ChatChunk(tool_calls=[ToolCallRequest(id="c_slow", name="slow_op", arguments_json="{}")])],
            [ChatChunk(delta_text="Should not run")],
        ]
    )
    cancel_agent = Agent(client=cancel_client, memory=memory, settings=settings, registry=registry)
    turn_task = asyncio.create_task(cancel_agent.run_turn("Do slow thing"))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    cancel_agent.cancel()
    cancel_reply = await asyncio.wait_for(turn_task, timeout=2.0)
    assert cancelled.is_set()
    assert cancel_reply == ""
    assert len(cancel_client.calls) == 1


@pytest.mark.asyncio
async def test_cli_registers_builtin_tools_and_stop_command(tmp_path: Path) -> None:
    """CLI wires all built-in providers and /stop triggers emergency cancellation."""
    from alfred.cli import _handle_slash_command, build_tool_registry

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    registry, confirm_mgr = build_tool_registry(settings, memory)

    expected = {
        "get_time",
        "set_volume",
        "open_app",
        "close_app",
        "open_url",
        "web_search",
        "check_permissions",
        "mouse_click",
        "scroll",
        "press_shortcut",
        "type_text",
        "read_note",
        "write_note",
        "read_file",
        "write_file",
        "delete_file",
        "run_shell",
        "remember_fact",
        "list_memories",
        "forget_fact",
    }
    assert expected.issubset(set(registry.tools))

    stopped: list[str] = []
    client = _SequenceFakeClient([])
    agent = Agent(client=client, memory=memory, settings=settings, registry=registry)
    pending = asyncio.create_task(confirm_mgr.request("run_shell", "ls"))
    await asyncio.sleep(0.02)
    action = _handle_slash_command("/stop", agent, memory, on_stop=lambda: stopped.append("yes"))
    assert action is None
    assert stopped == ["yes"]
    # Also ensure confirm_mgr.cancel_all works directly
    assert confirm_mgr.cancel_all() == 1
    assert await pending == (False, "cancelled")


@pytest.mark.asyncio
async def test_cli_emergency_stop_settles_voice_pipeline_to_idle(tmp_path: Path) -> None:
    """Emergency stop transitions VoicePipeline to IDLE instead of opening LISTENING."""
    from alfred.cli import _CLIRuntimeCoordinator
    from alfred.voice.pipeline import VoicePipeline, VoiceState

    class _FakeAudioIO:
        aec_active = True

        def __init__(self) -> None:
            self.stopped = 0

        def start_capture(self, _cb: Any) -> None:
            pass

        def stop_capture(self) -> None:
            pass

        def stop_playback(self) -> None:
            self.stopped += 1

        def is_playing(self) -> bool:
            return False

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    client = _SequenceFakeClient([])
    agent = Agent(client=client, memory=memory, settings=settings, registry=None)
    audio_io = _FakeAudioIO()
    pipeline = VoicePipeline(settings, audio_io)
    await pipeline.start()

    coordinator = _CLIRuntimeCoordinator(agent)
    coordinator.pipeline = pipeline

    try:
        for active_state in (
            VoiceState.SPEAKING,
            VoiceState.THINKING,
            VoiceState.AWAITING_CONFIRMATION,
            VoiceState.LISTENING,
        ):
            pipeline._set_state(active_state)
            coordinator.emergency_stop()
            assert pipeline.state == VoiceState.IDLE
    finally:
        await pipeline.stop()


@pytest.mark.asyncio
async def test_cli_confirm_resolution_cancels_queued_and_inflight_voice_prompt(
    tmp_path: Path,
) -> None:
    """Resolving or stopping cancels queued enter_confirmation tasks before stale entry."""
    import threading
    import time

    from alfred.cli import _CLIRuntimeCoordinator

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    client = _SequenceFakeClient([])
    agent = Agent(client=client, memory=memory, settings=settings, registry=None)

    enter_calls: list[str] = []
    exit_calls: list[int] = []
    enter_started = asyncio.Event()
    enter_cancelled = asyncio.Event()
    hold_enter = asyncio.Event()

    class _SpyPipeline:
        async def enter_confirmation(
            self, request_id: str, _prompt: str, *, destructive: bool = False
        ) -> None:
            enter_calls.append(request_id)
            enter_started.set()
            try:
                await hold_enter.wait()
            except asyncio.CancelledError:
                enter_cancelled.set()
                raise

        def exit_confirmation(self) -> None:
            exit_calls.append(len(exit_calls) + 1)

        def interrupt(self, _next_state: Any = None) -> bool:
            return True

    coordinator = _CLIRuntimeCoordinator(agent)
    coordinator.pipeline = _SpyPipeline()

    # Case 1: Resolved immediately after on_confirm_request, before queued task runs.
    req1 = ConfirmRequest(
        request_id="req-race-1",
        tool_name="run_shell",
        summary="echo hi",
        destructive=True,
        expires_at=time.time() + 30.0,
    )
    await coordinator.on_confirm_request(req1)
    coordinator.on_confirm_resolved(req1.request_id, True, "cli")
    await asyncio.sleep(0.02)
    assert enter_calls == []
    assert len(exit_calls) == 1
    assert coordinator._confirm_tasks == {}

    # Case 2: Emergency stop immediately after on_confirm_request, before queued task runs.
    req2 = ConfirmRequest(
        request_id="req-race-2",
        tool_name="delete_file",
        summary="Delete note",
        destructive=True,
        expires_at=time.time() + 30.0,
    )
    await coordinator.on_confirm_request(req2)
    coordinator.emergency_stop()
    await asyncio.sleep(0.02)
    assert enter_calls == []
    assert coordinator._confirm_tasks == {}

    # Case 3: Resolved from another thread before queued task runs.
    req3 = ConfirmRequest(
        request_id="req-race-3",
        tool_name="write_note",
        summary="Write note",
        expires_at=time.time() + 30.0,
    )
    await coordinator.on_confirm_request(req3)
    thread = threading.Thread(
        target=coordinator.on_confirm_resolved,
        args=(req3.request_id, False, "voice"),
    )
    thread.start()
    thread.join(timeout=1.0)
    await asyncio.sleep(0.02)
    assert enter_calls == []
    assert len(exit_calls) == 2
    assert coordinator._confirm_tasks == {}

    # Case 4: Resolved mid-flight while enter_confirmation is awaiting.
    req4 = ConfirmRequest(
        request_id="req-inflight-4",
        tool_name="close_app",
        summary="Quit Safari",
        expires_at=time.time() + 30.0,
    )
    await coordinator.on_confirm_request(req4)
    await asyncio.wait_for(enter_started.wait(), timeout=1.0)
    coordinator.on_confirm_resolved(req4.request_id, False, "timeout")
    await asyncio.wait_for(enter_cancelled.wait(), timeout=1.0)
    await asyncio.sleep(0.02)
    assert enter_calls == ["req-inflight-4"]
    assert len(exit_calls) == 3
    assert coordinator._confirm_tasks == {}



async def test_read_file_denies_credential_files_and_redacts_secrets(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    settings, _memory, guard, _mgr, _seen, registry = _make_harness(tmp_path)
    registry.register_provider(FilesToolProvider(settings, guard))

    targets = [
        home / ".netrc",
        home / ".npmrc",
        home / ".git-credentials",
        home / ".kube" / "config",
        home / ".docker" / "config.json",
        settings.mcp_config_path,
    ]
    link = tmp_path / "innocent.txt"
    link.symlink_to(settings.mcp_config_path)
    for target in [*targets, link]:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("hunter2", encoding="utf-8")
        raw = await registry.execute("read_file", {"path": str(target)})
        assert json.loads(raw)["status"] == "blocked", target
        assert "hunter2" not in raw

    source = tmp_path / "app.py"
    source.write_text("name = 'x'\nAPI_KEY=sk-proj-1234567890abcdefghij\n", encoding="utf-8")
    result = json.loads(await registry.execute("read_file", {"path": str(source)}))
    assert result["redacted"] is True
    assert "sk-proj-" not in result["content"]
    assert "name = 'x'" in result["content"]

    source.write_text("name = 'x'\n", encoding="utf-8")
    clean = json.loads(await registry.execute("read_file", {"path": str(source)}))
    assert clean["redacted"] is False
    assert clean["content"] == "name = 'x'\n"


async def test_cli_emergency_stop_cancels_coding_jobs() -> None:
    from alfred.cli import _CLIRuntimeCoordinator

    cancelled = asyncio.Event()

    class _Agent:
        def cancel(self) -> None:
            pass

    class _CodingManager:
        async def cancel_all(self) -> int:
            cancelled.set()
            return 1

    coordinator = _CLIRuntimeCoordinator(agent=_Agent())  # type: ignore[arg-type]
    coordinator.coding_manager = _CodingManager()  # type: ignore[assignment]
    coordinator.emergency_stop()
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)
