"""Tests for the Alfred FastAPI server, WebSocket EventBus, bearer auth, and CLI entrypoint."""

from __future__ import annotations

import asyncio
import inspect
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from alfred.brain.client import LLMClient, LLMStatus, ToolCallRequest
from alfred.brain.memory import ActionLogEntry, MemoryStore
from alfred.config import Settings
from alfred.main import build_uvicorn_config, validate_loopback_host
from alfred.main import main as server_main
from alfred.server import EventBus, create_app
from alfred.server.api import ChatRequest, _verify_token
from alfred.tools.safety import ConfirmationManager
from alfred.voice.pipeline import VoicePipeline, VoiceState

_TEST_TOKEN = "test-loopback-token-12345"


def _auth_headers(token: str = _TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _request_and_drain(
    confirm_mgr: ConfirmationManager, **kwargs: Any
) -> tuple[bool, str]:
    """Request confirmation and keep this loop alive until on_resolved has finished.

    The callback runs as a separate task on the requesting loop. A short-lived worker loop could
    otherwise exit first, losing the confirm_resolved broadcast and hanging ws.receive_json().
    """
    finished = asyncio.Event()
    orig_on_resolved = confirm_mgr.on_resolved
    assert orig_on_resolved is not None

    async def _on_resolved(request_id: str, approved: bool, source: str) -> None:
        try:
            await orig_on_resolved(request_id, approved, source)  # type: ignore[misc]
        finally:
            finished.set()

    confirm_mgr.on_resolved = _on_resolved
    outcome = await confirm_mgr.request(**kwargs)
    await asyncio.wait_for(finished.wait(), timeout=2.0)
    return outcome


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_settings(tmp_path: Path, llm_port: int | None = None) -> Settings:
    settings = Settings(data_dir=str(tmp_path / "data"))
    if llm_port is not None:
        settings.llm.base_url = f"http://127.0.0.1:{llm_port}/v1"
        settings.llm.timeout_seconds = 1.0
    return settings


class _FakeLLMClient:
    def __init__(self, status: LLMStatus | None = None) -> None:
        self.status = status or LLMStatus(
            online=True,
            model="Qwen4-35B-A3B",
            vision=True,
            reasoning_efforts=["low", "high", "xhigh"],
        )
        self.closed = False

    async def check_health(self) -> LLMStatus:
        return self.status

    async def aclose(self) -> None:
        self.closed = True


class _FakeAudioIO:
    def __init__(self, *, aec_active: bool = True) -> None:
        self.aec_active = aec_active


class _FakeVoicePipeline:
    def __init__(self, *, aec_active: bool = True) -> None:
        self.audio_io = _FakeAudioIO(aec_active=aec_active)
        self.state = VoiceState.IDLE
        self.enabled = True
        self.started = False
        self.stopped = False
        self.interrupt_calls: list[VoiceState] = []
        self.exit_confirm_calls = 0
        self.trigger_listen_calls = 0
        self.enter_confirm_calls: list[tuple[str, str, bool]] = []
        self.enter_confirm_cancelled = threading.Event()
        self.on_event: Any = None

    async def start(self) -> None:
        self.started = True
        self.enabled = True
        self.state = VoiceState.IDLE

    async def stop(self) -> None:
        self.stopped = True
        self.enabled = False
        self.state = VoiceState.STOPPED

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.state = VoiceState.IDLE if self.enabled else VoiceState.STOPPED

    def trigger_listen(self) -> None:
        self.trigger_listen_calls += 1
        self.state = VoiceState.LISTENING

    def interrupt(self, next_state: VoiceState = VoiceState.LISTENING) -> bool:
        self.interrupt_calls.append(next_state)
        self.state = next_state
        return True

    async def enter_confirmation(
        self, request_id: str, prompt: str, *, destructive: bool = False
    ) -> None:
        self.enter_confirm_calls.append((request_id, prompt, destructive))
        self.state = VoiceState.AWAITING_CONFIRMATION
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            self.enter_confirm_cancelled.set()
            raise

    def exit_confirmation(self, next_state: VoiceState = VoiceState.IDLE) -> None:
        self.exit_confirm_calls += 1
        if self.state == VoiceState.AWAITING_CONFIRMATION:
            self.state = next_state


class _FakeAgent:
    def __init__(self, memory: MemoryStore, *, delay_seconds: float = 0.0) -> None:
        self.memory = memory
        self.session_id: str | None = None
        self.effort_mode = "auto"
        self.cancelled = False
        self.delay_seconds = delay_seconds
        self.calls: list[tuple[str, str, str | None]] = []

    def set_effort_mode(self, mode: str) -> str:
        if mode not in {"auto", "low", "high", "xhigh"}:
            raise ValueError(f"Invalid effort mode: {mode}")
        self.effort_mode = mode
        return mode

    def cancel(self) -> None:
        self.cancelled = True

    def describe_call(self, tc: ToolCallRequest) -> str:
        return f"About to use {tc.name}"

    async def run_turn(
        self,
        user_text: str,
        *,
        input_source: str = "text",
        session_id: str | None = None,
        on_delta: Any = None,
        on_reasoning_delta: Any = None,
        on_tool_call: Any = None,
        on_draft_discarded: Any = None,
        on_step: Any = None,
        on_new_chat: Any = None,
    ) -> str:
        sid = session_id or self.session_id or self.memory.create_session()
        self.session_id = sid
        self.calls.append((user_text, input_source, sid))
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if on_tool_call is not None:
            tc = ToolCallRequest(id="call_1", name="get_time", arguments_json="{}")
            res = on_tool_call(tc)
            if inspect.isawaitable(res):
                await res
        for chunk in ("Hello, ", "sir."):
            if on_delta is not None:
                res = on_delta(chunk)
                if inspect.isawaitable(res):
                    await res
        return "Hello, sir."


def test_bearer_auth_guards_rest_and_websocket(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=_FakeAgent(memory),
        voice_pipeline=_FakeVoicePipeline(aec_active=True),
    )

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        assert client.get("/api/status").status_code == 401
        assert client.get("/api/status", headers=_auth_headers("wrong-token")).status_code == 401
        assert client.get("/api/status", headers={"Authorization": f"Basic {_TEST_TOKEN}"}).status_code == 401
        assert _verify_token("non-ascii-\u00e9", _TEST_TOKEN) is False
        assert client.post("/api/stop").status_code == 401
        assert client.get("/api/memory").status_code == 401
        assert client.get("/api/logs").status_code == 401

        status_resp = client.get("/api/status", headers=_auth_headers())
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["llm"]["online"] is True
        assert body["llm"]["model"] == "Qwen4-35B-A3B"
        assert "permissions" in body
        assert set(["microphone", "accessibility", "screen_recording"]).issubset(
            body["permissions"].keys()
        )
        assert body["effort_mode"] == "auto"
        assert body["aec_active"] is True
        assert body["voice_enabled"] is True
        assert body["voice_state"] == "idle"

        with pytest.raises(WebSocketDisconnect) as exc_missing:
            with client.websocket_connect("/ws"):
                pass
        assert exc_missing.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as exc_bad:
            with client.websocket_connect("/ws?token=wrong-token"):
                pass
        assert exc_bad.value.code == 1008

        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            ws.send_text("ping")


def test_emergency_stop_endpoint_cancels_pending_confirmations(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    agent = _FakeAgent(memory)
    voice = _FakeVoicePipeline()
    confirm_mgr = ConfirmationManager(timeout_seconds=10.0)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,
        voice_pipeline=voice,
        confirm_mgr=confirm_mgr,
    )

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            result_holder: dict[str, tuple[bool, str]] = {}
            req_ready = threading.Event()

            async def _wait_for_confirm() -> None:
                orig_on_request = confirm_mgr.on_request

                async def _wrapped(req: Any) -> None:
                    if orig_on_request is not None:
                        await orig_on_request(req)
                    req_ready.set()

                confirm_mgr.on_request = _wrapped
                result_holder["outcome"] = await _request_and_drain(
                    confirm_mgr,
                    tool_name="run_shell",
                    summary="echo hello",
                    args_redacted={"command": "echo hello"},
                    destructive=True,
                    request_id="req-stop-1",
                )

            loop = asyncio.new_event_loop()
            worker = threading.Thread(
                target=lambda: loop.run_until_complete(_wait_for_confirm()),
                daemon=True,
            )
            worker.start()
            assert req_ready.wait(timeout=2.0)

            first_event = ws.receive_json()
            assert first_event["type"] == "confirm_request"
            assert first_event["payload"]["request_id"] == "req-stop-1"

            stop_resp = client.post("/api/stop", headers=_auth_headers())
            assert stop_resp.status_code == 200
            assert stop_resp.json()["state"] == "stopped"

            worker.join(timeout=2.0)
            loop.close()
            assert result_holder["outcome"] == (False, "cancelled")
            assert agent.cancelled is True
            assert voice.interrupt_calls == [VoiceState.STOPPED]

            seen_events = [ws.receive_json(), ws.receive_json()]
            event_types = [e["type"] for e in seen_events]
            assert "confirm_resolved" in event_types
            assert "state_changed" in event_types
            resolved = next(e for e in seen_events if e["type"] == "confirm_resolved")
            assert resolved["payload"] == {
                "request_id": "req-stop-1",
                "approved": False,
                "source": "cancelled",
            }
            stopped_ev = next(e for e in seen_events if e["type"] == "state_changed")
            assert stopped_ev["payload"]["state"] == "stopped"


def test_status_reports_llm_offline_cleanly(tmp_path: Path) -> None:
    dead_port = _unused_loopback_port()
    settings = _make_settings(tmp_path, llm_port=dead_port)
    real_client = LLMClient(settings)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=real_client,
    )

    with TestClient(app) as client:
        resp = client.get("/api/status", headers=_auth_headers())
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["llm"]["online"] is False
        assert payload["llm"]["error"]


def test_chat_streams_ws_events_and_confirm_click_resolves_atomically(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    agent = _FakeAgent(memory)
    confirm_mgr = ConfirmationManager(timeout_seconds=10.0)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,
        confirm_mgr=confirm_mgr,
    )

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            chat_resp = client.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "What time is it?"},
            )
            assert chat_resp.status_code == 200
            chat_body = chat_resp.json()
            assert chat_body["reply"] == "Hello, sir."
            assert chat_body["cancelled"] is False
            assert chat_body["session_id"]

            events = [ws.receive_json() for _ in range(4)]
            assert [e["type"] for e in events] == [
                "tool_call",
                "token_delta",
                "token_delta",
                "turn_complete",
            ]
            assert events[0]["payload"]["name"] == "get_time"
            assert events[1]["payload"]["delta"] == "Hello, "
            assert events[2]["payload"]["delta"] == "sir."
            assert events[3]["payload"]["reply"] == "Hello, sir."
            assert events[3]["payload"]["session_id"] == chat_body["session_id"]

            # UI click wins atomically over any duplicate resolution.
            outcome: dict[str, tuple[bool, str]] = {}
            ready = threading.Event()

            async def _pending() -> None:
                orig = confirm_mgr.on_request

                async def _wrapped(req: Any) -> None:
                    if orig is not None:
                        await orig(req)
                    ready.set()

                confirm_mgr.on_request = _wrapped
                outcome["val"] = await _request_and_drain(
                    confirm_mgr,
                    tool_name="write_note",
                    summary="Save meeting notes",
                    request_id="req-click-1",
                )

            loop = asyncio.new_event_loop()
            t = threading.Thread(target=lambda: loop.run_until_complete(_pending()), daemon=True)
            t.start()
            assert ready.wait(timeout=2.0)

            assert ws.receive_json()["type"] == "confirm_request"

            first_click = client.post(
                "/api/confirm",
                headers=_auth_headers(),
                json={"request_id": "req-click-1", "approved": True},
            )
            assert first_click.status_code == 200
            assert first_click.json()["resolved"] is True

            second_click = client.post(
                "/api/confirm",
                headers=_auth_headers(),
                json={"request_id": "req-click-1", "approved": False},
            )
            assert second_click.status_code == 200
            assert second_click.json()["resolved"] is False

            t.join(timeout=2.0)
            loop.close()
            assert outcome["val"] == (True, "ui_click")

            resolved_ev = ws.receive_json()
            assert resolved_ev["type"] == "confirm_resolved"
            assert resolved_ev["payload"] == {
                "request_id": "req-click-1",
                "approved": True,
                "source": "ui_click",
            }


async def test_window_capture_ack_unblocks_hide_and_times_out_headlessly() -> None:
    bus = EventBus(capture_ack_timeout=0.1)

    # No connected WS clients: returns immediately without waiting for timeout.
    t0 = time.monotonic()
    await bus.hide_for_capture()
    await bus.restore_after_capture()
    assert time.monotonic() - t0 < 0.05

    # With a mock client that acks immediately on receiving hide_for_capture.
    sent: list[dict[str, Any]] = []

    class _AckingWS:
        async def accept(self) -> None:
            return None

        async def send_json(self, data: dict[str, Any]) -> None:
            sent.append(data)
            if data["type"] == "hide_for_capture":
                assert bus.ack_capture() is True

    ws = _AckingWS()
    await bus.connect(ws)  # type: ignore[arg-type]
    t1 = time.monotonic()
    await bus.hide_for_capture()
    await bus.restore_after_capture()
    assert time.monotonic() - t1 < 0.05
    assert [m["type"] for m in sent] == ["hide_for_capture", "restore_after_capture"]

    # With a client that never acks: times out cleanly instead of hanging.
    bus.disconnect(ws)  # type: ignore[arg-type]

    class _SilentWS:
        async def accept(self) -> None:
            return None

        async def send_json(self, data: dict[str, Any]) -> None:
            sent.append(data)

    silent = _SilentWS()
    await bus.connect(silent)  # type: ignore[arg-type]
    t2 = time.monotonic()
    await bus.hide_for_capture()
    elapsed = time.monotonic() - t2
    assert 0.08 <= elapsed < 0.5


def test_config_effort_voice_memory_logs_and_capture_ack_routes(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    fact = memory.add_memory("Prefers dark mode")
    memory.record_action(
        ActionLogEntry(
            tool_name="set_volume",
            safety_tier="safe",
            decision="auto",
            status="ok",
            duration_ms=12,
            args_redacted={"level": 50},
            summary="Set output volume to 50%",
        )
    )
    voice = _FakeVoicePipeline()
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=_FakeAgent(memory),
        voice_pipeline=voice,
    )

    with TestClient(app) as client:
        assert client.post(
            "/api/config/effort", headers=_auth_headers(), json={"mode": "high"}
        ).json() == {"effort_mode": "high"}
        assert client.post(
            "/api/config/effort", headers=_auth_headers(), json={"mode": "invalid"}
        ).status_code == 422

        toggle_off = client.post(
            "/api/voice/toggle", headers=_auth_headers(), json={"enabled": False}
        )
        assert toggle_off.status_code == 200
        assert toggle_off.json()["enabled"] is False
        assert voice.enabled is False

        listen_disabled = client.post("/api/voice/listen", headers=_auth_headers())
        assert listen_disabled.status_code == 503

        toggle_on = client.post(
            "/api/voice/toggle", headers=_auth_headers(), json={"enabled": True}
        )
        assert toggle_on.status_code == 200
        assert toggle_on.json()["enabled"] is True

        listen_ok = client.post("/api/voice/listen", headers=_auth_headers())
        assert listen_ok.status_code == 200
        assert voice.trigger_listen_calls == 1

        ack_resp = client.post("/api/window/capture-ack", headers=_auth_headers())
        assert ack_resp.status_code == 200
        assert ack_resp.json() == {"acked": False}

        mems = client.get("/api/memory", headers=_auth_headers())
        assert mems.status_code == 200
        assert mems.json()["memories"][0]["content"] == "Prefers dark mode"

        del_ok = client.delete(f"/api/memory/{fact.id}", headers=_auth_headers())
        assert del_ok.status_code == 200
        assert del_ok.json() == {"deleted": True, "id": fact.id}
        assert client.delete(f"/api/memory/{fact.id}", headers=_auth_headers()).status_code == 404

        logs_resp = client.get("/api/logs?limit=10", headers=_auth_headers())
        assert logs_resp.status_code == 200
        assert logs_resp.json()["logs"][0]["tool_name"] == "set_volume"


def test_main_refuses_non_loopback_host() -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    for bad in ("0.0.0.0", "::", "localhost", "192.168.1.5"):
        with pytest.raises(ValueError):
            validate_loopback_host(bad)

    exit_code = server_main(["--host", "0.0.0.0"])
    assert exit_code != 0


def test_stop_cancels_inflight_chat_and_stale_voice_confirm_task(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    agent = _FakeAgent(memory, delay_seconds=5.0)
    voice = _FakeVoicePipeline()
    confirm_mgr = ConfirmationManager(timeout_seconds=10.0)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,
        voice_pipeline=voice,
        confirm_mgr=confirm_mgr,
    )

    with TestClient(app) as client:
        chat_result: dict[str, Any] = {}
        chat_thread = threading.Thread(
            target=lambda: chat_result.update(
                status=client.post(
                    "/api/chat",
                    headers=_auth_headers(),
                    json={"message": "Long running task"},
                )
            ),
            daemon=True,
        )
        chat_thread.start()

        # Also open a confirmation so voice enter_confirmation task is spawned.
        req_ready = threading.Event()
        confirm_result: dict[str, Any] = {}

        async def _pending() -> None:
            orig = confirm_mgr.on_request

            async def _wrapped(req: Any) -> None:
                if orig is not None:
                    await orig(req)
                req_ready.set()

            confirm_mgr.on_request = _wrapped
            confirm_result["outcome"] = await confirm_mgr.request(
                tool_name="delete_file",
                summary="Delete temp.txt",
                destructive=True,
                request_id="req-stale-1",
            )

        loop = asyncio.new_event_loop()
        confirm_thread = threading.Thread(
            target=lambda: loop.run_until_complete(_pending()),
            daemon=True,
        )
        confirm_thread.start()
        assert req_ready.wait(timeout=2.0)

        for _ in range(40):
            if voice.state == VoiceState.AWAITING_CONFIRMATION and len(agent.calls) == 1:
                break
            time.sleep(0.01)
        assert voice.state == VoiceState.AWAITING_CONFIRMATION
        assert len(agent.calls) == 1

        stop_resp = client.post("/api/stop", headers=_auth_headers())
        assert stop_resp.status_code == 200
        assert stop_resp.json()["state"] == "stopped"

        chat_thread.join(timeout=2.0)
        confirm_thread.join(timeout=2.0)
        loop.close()

        assert chat_result["status"].status_code == 200
        assert chat_result["status"].json()["cancelled"] is True
        assert confirm_result["outcome"] == (False, "cancelled")
        assert voice.enter_confirm_cancelled.wait(timeout=1.0)
        assert voice.interrupt_calls == [VoiceState.STOPPED]


async def test_voice_preamble_before_confirm_tool_does_not_self_cancel(tmp_path: Path) -> None:
    import numpy as np

    class _SimpleAudioIO:
        aec_active = True

        def start_capture(self, _on_frame: Any) -> None:
            return None

        def stop_capture(self) -> None:
            return None

        def play_pcm(self, _pcm: np.ndarray, _sample_rate: int) -> None:
            return None

        def stop_playback(self) -> None:
            return None

        def is_playing(self) -> bool:
            return False

    class _SimpleTTS:
        def __init__(self) -> None:
            self.synthesized: list[str] = []
            self.preamble_started = threading.Event()
            self.preamble_stopped = threading.Event()
            self._cancel = threading.Event()

        def synthesize(self, text: str) -> tuple[np.ndarray, int]:
            self.synthesized.append(text)
            if text == "Sure, I will delete that file.":
                self._cancel.clear()
                self.preamble_started.set()
                if self._cancel.wait(timeout=2.0):
                    self.preamble_stopped.set()
                    return np.zeros(0, dtype=np.float32), 22050
            return np.full(100, 0.1, dtype=np.float32), 22050

        def stop(self) -> None:
            self._cancel.set()

    class _PreambleConfirmAgent:
        def __init__(self, mgr: ConfirmationManager, mem: MemoryStore, tts_obj: _SimpleTTS) -> None:
            self.mgr = mgr
            self.memory = mem
            self.tts_obj = tts_obj
            self.session_id: str | None = None
            self.effort_mode = "auto"
            self.cancelled = False
            self.confirm_outcome: tuple[bool, str] | None = None
            self.confirm_started = asyncio.Event()

        def set_effort_mode(self, mode: str) -> str:
            self.effort_mode = mode
            return mode

        def cancel(self) -> None:
            self.cancelled = True

        async def run_turn(
            self,
            _text: str,
            *,
            input_source: str = "text",
            session_id: str | None = None,
            on_delta: Any = None,
            on_tool_call: Any = None,
            on_draft_discarded: Any = None,
            on_step: Any = None,
            on_new_chat: Any = None,
        ) -> str:
            assert input_source == "voice"
            self.session_id = session_id or self.memory.create_session()
            await on_delta("Sure, I will delete that file.")
            assert await asyncio.to_thread(self.tts_obj.preamble_started.wait, 2.0)
            self.confirm_started.set()
            self.confirm_outcome = await self.mgr.request(
                tool_name="delete_file",
                summary="Delete temp.txt",
                destructive=True,
                request_id="req-preamble-1",
            )
            if self.confirm_outcome == (True, "ui_click") and not self.cancelled:
                await on_delta("Done, deleted temp.txt.")
                return "Done, deleted temp.txt."
            return "Aborted."

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    confirm_mgr = ConfirmationManager(timeout_seconds=10.0)
    tts = _SimpleTTS()
    agent = _PreambleConfirmAgent(confirm_mgr, memory, tts)
    pipeline = VoicePipeline(settings, _SimpleAudioIO(), stt=None, tts=tts)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,  # type: ignore[arg-type]
        voice_pipeline=pipeline,
        confirm_mgr=confirm_mgr,
    )
    runtime = app.state.runtime
    runtime.bind_loop(asyncio.get_running_loop())
    await pipeline.start()
    try:
        turn_task = asyncio.create_task(runtime.handle_voice_utterance("Delete temp.txt"))
        await asyncio.wait_for(agent.confirm_started.wait(), timeout=2.0)

        for _ in range(40):
            if pipeline.state == VoiceState.AWAITING_CONFIRMATION:
                break
            await asyncio.sleep(0.01)

        assert tts.preamble_stopped.is_set()
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        assert agent.cancelled is False
        assert not turn_task.done()

        # Approve via UI click: turn completes cleanly and speaks post-confirm reply.
        assert confirm_mgr.resolve("req-preamble-1", True, "ui_click") is True
        await asyncio.wait_for(turn_task, timeout=2.0)

        assert agent.cancelled is False
        assert agent.confirm_outcome == (True, "ui_click")
        assert tts.synthesized[0] == "Sure, I will delete that file."
        assert any("Confirm destructive action" in s for s in tts.synthesized)
        assert tts.synthesized[-1] == "Done, deleted temp.txt."
    finally:
        await pipeline.stop()


async def test_chat_endpoint_cancels_chat_task_on_client_disconnect(tmp_path: Path) -> None:
    started = asyncio.Event()
    turn_cancelled = asyncio.Event()
    post_disconnect_delta = asyncio.Event()

    class _BlockingAgent:
        def __init__(self, mem: MemoryStore) -> None:
            self.memory = mem
            self.session_id: str | None = None
            self.effort_mode = "auto"
            self.cancelled = False

        def set_effort_mode(self, mode: str) -> str:
            self.effort_mode = mode
            return mode

        def cancel(self) -> None:
            self.cancelled = True

        async def run_turn(
            self,
            _text: str,
            *,
            input_source: str = "text",
            session_id: str | None = None,
            on_delta: Any = None,
            on_tool_call: Any = None,
            on_draft_discarded: Any = None,
            on_step: Any = None,
            on_new_chat: Any = None,
        ) -> str:
            self.session_id = session_id or self.memory.create_session()
            started.set()
            try:
                await asyncio.sleep(10.0)
                if on_delta is not None:
                    await on_delta("should never emit")
                post_disconnect_delta.set()
                return "should never return"
            except asyncio.CancelledError:
                turn_cancelled.set()
                raise

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    agent = _BlockingAgent(memory)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,  # type: ignore[arg-type]
    )
    runtime = app.state.runtime
    runtime.bind_loop(asyncio.get_running_loop())

    post_chat_route = next(
        r.endpoint for r in app.routes if getattr(r, "path", None) == "/api/chat"
    )
    request_task = asyncio.create_task(post_chat_route(ChatRequest(message="Hang please")))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Simulate HTTP client disconnect cancelling the route handler (without /api/stop).
    request_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    assert turn_cancelled.is_set()
    assert agent.cancelled is True
    assert not post_disconnect_delta.is_set()
    assert not runtime._active_chat_tasks
    assert not runtime._stopped_chat_tasks


def test_uvicorn_config_disables_access_log_to_protect_ws_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret_token = "super-secret-ws-bearer-token-98765"
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=secret_token,
        start_voice=False,
        client=_FakeLLMClient(),
    )

    config = build_uvicorn_config(app, "127.0.0.1", 8765)
    assert config.host == "127.0.0.1"
    assert config.port == 8765
    assert config.access_log is False

    with pytest.raises(ValueError):
        build_uvicorn_config(app, "0.0.0.0", 8765)

    # Also confirm a real WS handshake through TestClient/uvicorn logging emits no secret token.
    with caplog.at_level("DEBUG"):
        with TestClient(app) as client:
            with client.websocket_connect(f"/ws?token={secret_token}") as ws:
                ws.send_text("ping")
    assert all(secret_token not in rec.getMessage() for rec in caplog.records)


def test_stop_transitions_voice_pipeline_to_stopped_drops_audio_level_and_resumes(
    tmp_path: Path,
) -> None:
    import numpy as np

    from alfred.voice.pipeline import VoicePipeline

    class _NoopAudioIO:
        aec_active = True

        def start_capture(self, _on_frame: Any) -> None:
            return None

        def stop_capture(self) -> None:
            return None

        def play_pcm(self, _pcm: np.ndarray, _sample_rate: int) -> None:
            return None

        def stop_playback(self) -> None:
            return None

        def is_playing(self) -> bool:
            return False

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    audio = _NoopAudioIO()
    clock_val = [10.0]
    pipeline = VoicePipeline(
        settings,
        audio,  # type: ignore[arg-type]
        stt=None,
        tts=None,
        clock=lambda: clock_val[0],
    )
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=_FakeAgent(memory),  # type: ignore[arg-type]
        voice_pipeline=pipeline,
    )
    runtime = app.state.runtime
    pipeline.on_event = runtime.handle_voice_event
    pipeline.on_interrupt = runtime.cancel_active_voice_turn

    with TestClient(app) as client:
        asyncio.run_coroutine_threadsafe(pipeline.start(), runtime._loop).result(timeout=2.0)

        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            # First POST /api/stop sets VoiceState.STOPPED (not IDLE).
            stop_resp = client.post("/api/stop", headers=_auth_headers())
            assert stop_resp.status_code == 200
            assert stop_resp.json()["state"] == "stopped"
            assert pipeline.state == VoiceState.STOPPED
            assert pipeline.enabled is True

            # Drain state_changed events emitted by stop.
            first = ws.receive_json()
            second = ws.receive_json()
            assert first["type"] == "state_changed"
            assert first["payload"]["state"] == "stopped"
            assert second["type"] == "state_changed"
            assert second["payload"]["state"] == "stopped"

            # Audio frames while STOPPED emit no audio_level and never trigger wake listening.
            clock_val[0] = 20.0
            pipeline.handle_audio_frame(np.full(1600, 0.2, dtype=np.float32), rms=0.2)
            assert pipeline.state == VoiceState.STOPPED

            # Stale in-flight audio_level with state="idle" is dropped by handle_voice_event.
            asyncio.run_coroutine_threadsafe(
                runtime.handle_voice_event("audio_level", {"level": 0.4, "state": "idle"}),
                runtime._loop,
            ).result(timeout=2.0)
            assert pipeline.state == VoiceState.STOPPED

            # Explicit POST /api/voice/listen resumes cleanly from STOPPED -> LISTENING.
            listen_resp = client.post("/api/voice/listen", headers=_auth_headers())
            assert listen_resp.status_code == 200
            assert listen_resp.json() == {"state": "listening"}
            assert pipeline.state == VoiceState.LISTENING
            next_ev = ws.receive_json()
            assert next_ev == {
                "type": "state_changed",
                "payload": {"state": "listening", "previous": "stopped"},
            }

            # Stop again, then verify POST /api/voice/toggle {"enabled": true} resumes -> IDLE.
            stop_resp2 = client.post("/api/stop", headers=_auth_headers())
            assert stop_resp2.status_code == 200
            assert pipeline.state == VoiceState.STOPPED

            toggle_resp = client.post(
                "/api/voice/toggle",
                headers=_auth_headers(),
                json={"enabled": True},
            )
            assert toggle_resp.status_code == 200
            assert toggle_resp.json() == {"enabled": True, "voice_state": "idle"}
            assert pipeline.state == VoiceState.IDLE


def test_cors_preflight_allows_desktop_origins_and_rejects_foreign(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
    )
    with TestClient(app) as client:
        for origin in ("http://localhost:1420", "tauri://localhost"):
            resp = client.options(
                "/api/status",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "Authorization",
                },
            )
            assert resp.status_code == 200
            assert resp.headers.get("access-control-allow-origin") == origin
            allowed_headers = (resp.headers.get("access-control-allow-headers") or "").lower()
            assert "authorization" in allowed_headers

        foreign = client.options(
            "/api/status",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization",
            },
        )
        assert "access-control-allow-origin" not in foreign.headers


def test_uvicorn_token_redaction_filter_masks_ws_query_token() -> None:
    import logging

    from alfred.main import _RedactTokenFilter

    filt = _RedactTokenFilter()
    record = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "WebSocket %s" [accepted]',
        args=("127.0.0.1:62402", "/ws?token=secret123"),
        exc_info=None,
    )
    assert filt.filter(record) is True
    rendered = record.getMessage()
    assert "secret123" not in rendered
    assert "/ws?token=[REDACTED]" in rendered


def test_request_permission_endpoint_validates_auth_and_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alfred.tools.system import PermissionStatus

    called: list[str] = []

    def _fake_request(permission: str) -> PermissionStatus:
        called.append(permission)
        return PermissionStatus(
            microphone=True,
            accessibility=(permission == "accessibility"),
            screen_recording=False,
        )

    monkeypatch.setattr("alfred.server.api.request_macos_permission", _fake_request)
    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
    )
    with TestClient(app) as client:
        assert (
            client.post("/api/permissions/request", json={"permission": "accessibility"}).status_code
            == 401
        )
        assert (
            client.post(
                "/api/permissions/request",
                headers=_auth_headers(),
                json={"permission": "bogus"},
            ).status_code
            == 422
        )
        resp = client.post(
            "/api/permissions/request",
            headers=_auth_headers(),
            json={"permission": "accessibility"},
        )
        assert resp.status_code == 200
        assert called == ["accessibility"]
        perms = resp.json()["permissions"]
        assert perms["accessibility"] is True
        assert perms["all_granted"] is False
        assert isinstance(perms["instructions"], list)
        assert any("Screen Recording" in item for item in perms["instructions"])


def test_sessions_endpoints_auth_restore_switch_new_delete(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)

    older_id = memory.create_session()
    memory.append_message(older_id, "user", "First older question")
    memory.append_message(older_id, "assistant", "First older answer")

    latest_id = memory.create_session()
    memory.append_message(latest_id, "user", "Latest question")
    memory.append_message(latest_id, "assistant", "Latest answer")

    agent = _FakeAgent(memory)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,
    )

    with TestClient(app) as client:
        # Startup restores agent.session_id to the most recent session.
        assert agent.session_id == latest_id

        # All session routes require bearer auth.
        assert client.get("/api/sessions").status_code == 401
        assert client.post("/api/sessions/new").status_code == 401
        assert client.get(f"/api/sessions/{latest_id}/messages").status_code == 401
        assert client.post(f"/api/sessions/{latest_id}/select").status_code == 401
        assert client.delete(f"/api/sessions/{latest_id}").status_code == 401

        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            list_resp = client.get("/api/sessions", headers=_auth_headers())
            assert list_resp.status_code == 200
            list_body = list_resp.json()
            assert list_body["active_session_id"] == latest_id
            assert [s["id"] for s in list_body["sessions"]] == [latest_id, older_id]
            assert list_body["sessions"][0]["title"] == "Latest question"
            assert list_body["sessions"][0]["message_count"] == 2

            # GET messages returns chronological messages with IDs (404 on unknown).
            assert (
                client.get("/api/sessions/nonexistent/messages", headers=_auth_headers()).status_code
                == 404
            )
            msgs_resp = client.get(f"/api/sessions/{older_id}/messages", headers=_auth_headers())
            assert msgs_resp.status_code == 200
            assert [(m["role"], m["content"]) for m in msgs_resp.json()["messages"]] == [
                ("user", "First older question"),
                ("assistant", "First older answer"),
            ]

            # POST /api/sessions/new clears active session lazily (no empty row created).
            new_resp = client.post("/api/sessions/new", headers=_auth_headers())
            assert new_resp.status_code == 200
            assert new_resp.json() == {"session_id": None}
            assert agent.session_id is None
            assert len(memory.list_sessions()) == 2
            assert ws.receive_json() == {
                "type": "session_changed",
                "payload": {"session_id": None},
            }

            # POST /api/sessions/{id}/select sets active session and broadcasts session_changed.
            assert (
                client.post("/api/sessions/nonexistent/select", headers=_auth_headers()).status_code
                == 404
            )
            select_resp = client.post(f"/api/sessions/{older_id}/select", headers=_auth_headers())
            assert select_resp.status_code == 200
            select_body = select_resp.json()
            assert select_body["session_id"] == older_id
            assert len(select_body["messages"]) == 2
            assert agent.session_id == older_id
            assert ws.receive_json() == {
                "type": "session_changed",
                "payload": {"session_id": older_id},
            }

            # POST /api/chat with explicit session_id syncs agent.session_id.
            chat_resp = client.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "Follow up", "session_id": latest_id},
            )
            assert chat_resp.status_code == 200
            assert agent.session_id == latest_id
            for _ in range(4):
                ws.receive_json()

            # Deleting a non-active session leaves active_session_id untouched.
            del_other = client.delete(f"/api/sessions/{older_id}", headers=_auth_headers())
            assert del_other.status_code == 200
            assert del_other.json() == {
                "deleted": True,
                "id": older_id,
                "active_session_id": latest_id,
            }
            assert agent.session_id == latest_id

            # Deleting the active session clears agent.session_id and broadcasts session_changed.
            del_active = client.delete(f"/api/sessions/{latest_id}", headers=_auth_headers())
            assert del_active.status_code == 200
            assert del_active.json() == {
                "deleted": True,
                "id": latest_id,
                "active_session_id": None,
            }
            assert agent.session_id is None
            assert ws.receive_json() == {
                "type": "session_changed",
                "payload": {"session_id": None},
            }

            # Repeating delete returns 404.
            assert (
                client.delete(f"/api/sessions/{latest_id}", headers=_auth_headers()).status_code
                == 404
            )


def test_sessions_endpoints_return_409_while_chat_turn_is_active(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    sid = memory.create_session(title="Busy session")
    memory.append_message(sid, "user", "Hello")

    agent = _FakeAgent(memory, delay_seconds=0.35)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,
    )

    with TestClient(app) as client:
        chat_result: dict[str, int] = {}

        def _send_chat() -> None:
            resp = client.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "Slow turn", "session_id": sid},
            )
            chat_result["status"] = resp.status_code

        worker = threading.Thread(target=_send_chat, daemon=True)
        worker.start()

        deadline = time.monotonic() + 2.0
        while not app.state.runtime.has_active_turn():
            assert time.monotonic() < deadline, "Chat turn did not become active in time"
            time.sleep(0.01)

        assert client.post("/api/sessions/new", headers=_auth_headers()).status_code == 409
        assert (
            client.post(f"/api/sessions/{sid}/select", headers=_auth_headers()).status_code == 409
        )
        assert client.delete(f"/api/sessions/{sid}", headers=_auth_headers()).status_code == 409

        worker.join(timeout=2.0)
        assert chat_result["status"] == 200


def test_mcp_server_endpoints_auth_upsert_update_reload_delete(tmp_path: Path) -> None:

    fake_script = tmp_path / "api_fake_mcp.py"
    fake_script.write_text(
        "\n".join(
            [
                "import json, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    rid, method = msg.get('id'), msg.get('method')",
                "    if method == 'initialize':",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'api-fake','version':'1.0'}}})+'\\n')",
                "        sys.stdout.flush()",
                "    elif method == 'tools/list':",
                "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':rid,'result':{'tools':[{'name':'list_mail','description':'List mail','inputSchema':{'type':'object','properties':{}},'annotations':{'readOnlyHint':True}}]}})+'\\n')",
                "        sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
    )

    with TestClient(app) as client:
        assert client.get("/api/mcp/servers").status_code == 401
        assert client.post("/api/mcp/servers", json={"raw_json": "{}"}).status_code == 401
        assert client.post("/api/mcp/servers/hyperbox/reload").status_code == 401
        assert client.post("/api/mcp/servers/hyperbox/update", json={"enabled": False}).status_code == 401
        assert client.delete("/api/mcp/servers/hyperbox").status_code == 401

        assert client.get("/api/mcp/servers", headers=_auth_headers()).json() == {"servers": []}

        # Bad JSON yields 422.
        assert (
            client.post(
                "/api/mcp/servers",
                headers=_auth_headers(),
                json={"raw_json": "{bad json"},
            ).status_code
            == 422
        )

        # Paste JSON import connects live and redacts key.
        snippet = {
            "mcpServers": {
                "hyperbox": {
                    "command": sys.executable,
                    "args": [str(fake_script), "--key", "hbk_secret1234567890"],
                }
            }
        }
        import json as _json

        add_resp = client.post(
            "/api/mcp/servers",
            headers=_auth_headers(),
            json={"raw_json": _json.dumps(snippet), "safety": "smart"},
        )
        assert add_resp.status_code == 200
        body = add_resp.json()
        assert body["added"] == ["hyperbox"]
        assert len(body["servers"]) == 1
        srv = body["servers"][0]
        assert srv["connected"] is True
        assert "hbk_secret1234567890" not in _json.dumps(srv)
        assert srv["args_redacted"] == [str(fake_script), "--key", "[REDACTED]"]
        assert srv["tools"][0]["registered_name"] == "mcp_hyperbox_list_mail"

        # Update safety and disable/enable.
        upd_resp = client.post(
            "/api/mcp/servers/hyperbox/update",
            headers=_auth_headers(),
            json={"safety": "confirm"},
        )
        assert upd_resp.status_code == 200
        assert upd_resp.json()["server"]["safety"] == "confirm"
        assert upd_resp.json()["server"]["tools"][0]["safety_tier"] == "confirm"

        # Reload succeeds.
        reload_resp = client.post(
            "/api/mcp/servers/hyperbox/reload",
            headers=_auth_headers(),
        )
        assert reload_resp.status_code == 200
        assert reload_resp.json()["server"]["connected"] is True

        # Delete removes server; 404 on unknown.
        del_resp = client.delete("/api/mcp/servers/hyperbox", headers=_auth_headers())
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True, "name": "hyperbox"}
        assert client.delete("/api/mcp/servers/hyperbox", headers=_auth_headers()).status_code == 404
        assert (
            client.post("/api/mcp/servers/missing/reload", headers=_auth_headers()).status_code
            == 404
        )
        assert (
            client.post(
                "/api/mcp/servers/missing/update",
                headers=_auth_headers(),
                json={"enabled": False},
            ).status_code
            == 404
        )


def test_voice_config_preview_and_status_fields(tmp_path: Path, monkeypatch) -> None:
    import numpy as np
    from alfred.config import load_settings

    class _FakePlayAudioIO:
        def __init__(self) -> None:
            self.aec_active = True
            self.played: list[tuple[int, int]] = []

        def play_pcm(self, pcm: Any, sample_rate: int) -> None:
            self.played.append((int(pcm.size), int(sample_rate)))

    class _FakeTTS:
        def __init__(self) -> None:
            self.voice = "bm_george"
            self.speed = 1.0
            self.engine = "kokoro"
            self.samples: list[dict[str, Any]] = []
            self.synthesized: list[str] = []

        def set_voice(self, voice: str, speed: float | None = None) -> None:
            self.voice = voice
            if speed is not None:
                self.speed = speed

        def available_voices(self) -> list[dict[str, str]]:
            return [
                {"id": "bm_george", "label": "George · British, warm"},
                {"id": "bm_daniel", "label": "Daniel · British, crisp"},
            ]

        def synthesize(self, text: str, **sample: Any) -> tuple[Any, int]:
            self.synthesized.append(text)
            self.samples.append(sample)
            return np.full(240, 0.1, dtype=np.float32), 24000

    voice = _FakeVoicePipeline()
    voice.audio_io = _FakePlayAudioIO()  # type: ignore[assignment]
    voice.tts = _FakeTTS()  # type: ignore[attr-defined]

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        voice_pipeline=voice,
    )

    with TestClient(app) as client:
        assert client.post("/api/voice/config", json={"voice": "bm_daniel"}).status_code == 401
        assert client.post("/api/voice/preview").status_code == 401

        status_resp = client.get("/api/status", headers=_auth_headers())
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["tts_voice"] == "bm_george"
        assert status_body["tts_engine"] == "kokoro"
        assert status_body["tts_speed"] == 1.0
        assert [v["id"] for v in status_body["available_voices"]] == ["bm_george", "bm_daniel"]

        cfg_resp = client.post(
            "/api/voice/config",
            headers=_auth_headers(),
            json={"voice": "bm_daniel", "speed": 1.05},
        )
        assert cfg_resp.status_code == 200
        assert cfg_resp.json() == {
            "tts_voice": "bm_daniel",
            "tts_speed": 1.05,
            "tts_engine": "kokoro",
        }
        assert voice.tts.voice == "bm_daniel"  # type: ignore[attr-defined]
        assert settings.user_settings_path.is_file()

        monkeypatch.setenv("ALFRED_DATA_DIR", str(settings.resolved_data_dir))
        reloaded = load_settings()
        assert reloaded.voice.tts_voice == "bm_daniel"
        assert reloaded.voice.tts_speed == 1.05

        preview_resp = client.post(
            "/api/voice/preview",
            headers=_auth_headers(),
            json={"text": "Testing voice."},
        )
        assert preview_resp.status_code == 200
        assert preview_resp.json() == {
            "ok": True,
            "tts_voice": "bm_daniel",
            "tts_engine": "kokoro",
        }
        assert voice.tts.synthesized == ["Testing voice."]  # type: ignore[attr-defined]
        assert voice.audio_io.played == [(240, 24000)]  # type: ignore[attr-defined]

        # Settings can play a voice that is not saved, without changing the one in use.
        sample = {"voice": "bm_george", "speed": 1.3}
        sample_resp = client.post("/api/voice/preview", headers=_auth_headers(), json=sample)
        assert sample_resp.json()["tts_voice"] == "bm_george"
        assert voice.tts.samples == [{}, sample]  # type: ignore[attr-defined]
        assert (voice.tts.voice, settings.voice.tts_voice) == ("bm_daniel", "bm_daniel")  # type: ignore[attr-defined]
        too_fast = client.post("/api/voice/preview", headers=_auth_headers(), json={"speed": 9})
        assert too_fast.status_code == 422


def test_voice_barge_in_yes_confirm_completes_tool_and_speaks_reply(tmp_path: Path) -> None:
    import numpy as np

    class _BargeAudioIO:
        def __init__(self) -> None:
            self.aec_active = True
            self.on_frame: Any = None
            self.played: list[tuple[int, int]] = []

        def start_capture(self, on_frame: Any) -> None:
            self.on_frame = on_frame

        def stop_capture(self) -> None:
            self.on_frame = None

        def play_pcm(self, pcm: np.ndarray, sample_rate: int) -> None:
            self.played.append((int(pcm.size), int(sample_rate)))

        def stop_playback(self) -> None:
            pass

        def is_playing(self) -> bool:
            return False

    class _BargeSTT:
        def __init__(self) -> None:
            self._queue = ["yes confirm"]

        def transcribe(self, _pcm: np.ndarray, _sample_rate: int = 16000) -> str:
            return self._queue.pop(0) if self._queue else ""

    class _BargeTTS:
        def __init__(self) -> None:
            self.synthesized: list[str] = []
            self.prompt_started = threading.Event()
            self._cancel = threading.Event()
            self.calls = 0

        def synthesize(self, text: str) -> tuple[np.ndarray, int]:
            self.calls += 1
            self.synthesized.append(text)
            if self.calls == 1:
                self._cancel.clear()
                self.prompt_started.set()
                if self._cancel.wait(timeout=2.0):
                    raise RuntimeError("TTS stopped")
            return np.full(240, 0.1, dtype=np.float32), 24000

        def stop(self) -> None:
            self._cancel.set()

    confirm_mgr = ConfirmationManager(timeout_seconds=5.0)
    tool_state = {"executed": False}

    class _ConfirmingAgent:
        def __init__(self, memory: MemoryStore) -> None:
            self.memory = memory
            self.session_id: str | None = None
            self.effort_mode = "auto"
            self.cancelled = False

        def set_effort_mode(self, mode: str) -> str:
            self.effort_mode = mode
            return mode

        def cancel(self) -> None:
            self.cancelled = True

        async def run_turn(
            self,
            _text: str,
            *,
            input_source: str = "voice",
            session_id: str | None = None,
            on_delta: Any = None,
            on_reasoning_delta: Any = None,
            on_tool_call: Any = None,
            on_draft_discarded: Any = None,
            on_step: Any = None,
            on_new_chat: Any = None,
        ) -> str:
            sid = session_id or self.session_id or self.memory.create_session()
            self.session_id = sid
            approved, _src = await confirm_mgr.request(
                tool_name="mcp_hyperbox_send_draft",
                summary="Send email draft",
                destructive=True,
                request_id="req-barge-confirm",
            )
            if self.cancelled or not approved:
                return ""
            tool_state["executed"] = True
            if on_delta is not None:
                res = on_delta("Done, sir.")
                if inspect.isawaitable(res):
                    await res
            return "Done, sir."

    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    audio = _BargeAudioIO()
    tts = _BargeTTS()
    agent = _ConfirmingAgent(memory)
    pipeline = VoicePipeline(settings, audio, stt=_BargeSTT(), tts=tts)  # type: ignore[arg-type]

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
        agent=agent,  # type: ignore[arg-type]
        confirm_mgr=confirm_mgr,
        voice_pipeline=pipeline,
    )
    runtime = app.state.runtime
    pipeline.on_utterance = runtime.handle_voice_utterance
    pipeline.on_confirm_decision = confirm_mgr.resolve
    pipeline.on_event = runtime.handle_voice_event
    pipeline.on_interrupt = runtime.cancel_active_voice_turn

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            asyncio.run_coroutine_threadsafe(pipeline.start(), runtime._loop).result(timeout=2.0)

            fut = asyncio.run_coroutine_threadsafe(
                runtime.handle_voice_utterance("Send my draft"),
                runtime._loop,
            )

            assert tts.prompt_started.wait(timeout=2.0)
            deadline = time.monotonic() + 2.0
            while pipeline.state != VoiceState.SPEAKING:
                assert time.monotonic() < deadline
                time.sleep(0.005)

            # Barge in with 200ms speech + trailing silence ("yes confirm").
            frame_speech = np.full(1600, 0.1, dtype=np.float32)  # 100ms
            frame_silence = np.full(1600, 0.001, dtype=np.float32)  # 100ms
            pipeline.handle_audio_frame(frame_speech, rms=0.1)
            pipeline.handle_audio_frame(frame_speech, rms=0.1)
            for _ in range(10):
                pipeline.handle_audio_frame(frame_silence, rms=0.001)

            fut.result(timeout=3.0)

            assert agent.cancelled is False
            assert tool_state["executed"] is True

            turn_complete = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                ev = ws.receive_json()
                if ev["type"] == "turn_complete":
                    turn_complete = ev
                    break
            assert turn_complete is not None
            assert turn_complete["payload"]["cancelled"] is False
            assert turn_complete["payload"]["reply"] == "Done, sir."
            assert any("Done, sir." in s for s in tts.synthesized)


def test_set_window_mode_tool_broadcasts_over_ws_and_validates(tmp_path: Path) -> None:
    import json as _json

    from alfred.tools.safety import SafetyTier

    settings = _make_settings(tmp_path)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
    )
    runtime = app.state.runtime
    registry = app.state.agent.registry

    with TestClient(app) as client:
        tool = registry.tools["set_window_mode"]
        assert tool.safety_tier == SafetyTier.SAFE

        # Invalid mode returns error without needing UI.
        bad = _json.loads(
            asyncio.run_coroutine_threadsafe(
                registry.execute("set_window_mode", {"mode": "fullscreen"}),
                runtime._loop,
            ).result(timeout=2.0)
        )
        assert "error" in bad

        # Without a connected WS client, reports disconnected cleanly.
        no_ui = _json.loads(
            asyncio.run_coroutine_threadsafe(
                registry.execute("set_window_mode", {"mode": "orb"}),
                runtime._loop,
            ).result(timeout=2.0)
        )
        assert no_ui == {"error": "Alfred desktop UI is not connected."}

        # With a connected WS client, broadcasts set_window_mode with request_id and awaits ack.
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            fut_orb = asyncio.run_coroutine_threadsafe(
                registry.execute("set_window_mode", {"mode": "orb"}),
                runtime._loop,
            )
            ev_orb = ws.receive_json()
            assert ev_orb["type"] == "set_window_mode"
            assert ev_orb["payload"]["mode"] == "orb"
            req_id_orb = ev_orb["payload"]["request_id"]
            assert isinstance(req_id_orb, str) and req_id_orb

            assert client.post("/api/window/mode-ack", json={"request_id": req_id_orb}).status_code == 401
            ack_orb = client.post(
                "/api/window/mode-ack",
                headers=_auth_headers(),
                json={"request_id": req_id_orb},
            )
            assert ack_orb.status_code == 200
            assert ack_orb.json() == {"acked": True}
            assert _json.loads(fut_orb.result(timeout=2.0)) == {"ok": True, "mode": "orb"}

            fut_hud = asyncio.run_coroutine_threadsafe(
                registry.execute("set_window_mode", {"mode": "hud"}),
                runtime._loop,
            )
            ev_hud = ws.receive_json()
            assert ev_hud["type"] == "set_window_mode"
            assert ev_hud["payload"]["mode"] == "hud"
            req_id_hud = ev_hud["payload"]["request_id"]
            ack_hud = client.post(
                "/api/window/mode-ack",
                headers=_auth_headers(),
                json={"request_id": req_id_hud},
            )
            assert ack_hud.status_code == 200
            assert ack_hud.json() == {"acked": True}
            assert _json.loads(fut_hud.result(timeout=2.0)) == {"ok": True, "mode": "hud"}

        # Without ack, timeout returns an error cleanly instead of claiming success.
        app.state.event_bus._capture_ack_timeout = 0.05
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            res_timeout = _json.loads(
                asyncio.run_coroutine_threadsafe(
                    registry.execute("set_window_mode", {"mode": "orb"}),
                    runtime._loop,
                ).result(timeout=2.0)
            )
            assert ws.receive_json()["type"] == "set_window_mode"
            assert "error" in res_timeout


def test_coding_jobs_rest_endpoints_auth_list_cancel_open(tmp_path: Path) -> None:
    import stat as _stat

    fake_rex = tmp_path / "rex"
    fake_rex.write_text(
        """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[0] in ("new", "window", "split"):
    print(json.dumps({"session_id": "session:7", "window_id": "win:7", "block_ids": ["block:7"]}))
else:
    print("ok")
""",
        encoding="utf-8",
    )
    fake_rex.chmod(fake_rex.stat().st_mode | _stat.S_IXUSR)

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_agy.chmod(fake_agy.stat().st_mode | _stat.S_IXUSR)

    settings = _make_settings(tmp_path)
    settings.coding.rex_binary = str(fake_rex)
    settings.coding.agy_binary = str(fake_agy)
    memory = MemoryStore(settings.db_path)
    memory.set_kv("active_project", str(tmp_path))
    job = memory.create_coding_job(
        agent="agy",
        mode="edit",
        project_path=str(tmp_path),
        prompt="Update README",
        status="running",
        cli_session_id="conv-77",
    )

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeLLMClient(),
        memory=memory,
    )

    with TestClient(app) as client:
        # Startup cleanup marks orphaned running jobs as failed.
        assert client.get("/api/coding/jobs").status_code == 401
        assert client.post(f"/api/coding/jobs/{job.id}/cancel").status_code == 401
        assert client.post(f"/api/coding/jobs/{job.id}/open").status_code == 401

        list_resp = client.get("/api/coding/jobs?limit=10", headers=_auth_headers())
        assert list_resp.status_code == 200
        body = list_resp.json()
        assert body["active_project"] == str(tmp_path)
        assert len(body["jobs"]) == 1
        assert body["jobs"][0]["id"] == job.id
        assert body["jobs"][0]["status"] == "failed"

        # 404 on unknown job
        assert (
            client.post("/api/coding/jobs/missing/cancel", headers=_auth_headers()).status_code
            == 404
        )
        assert (
            client.post("/api/coding/jobs/missing/open", headers=_auth_headers()).status_code
            == 404
        )

        # Open existing job in Rex and persist session/block IDs
        open_resp = client.post(
            f"/api/coding/jobs/{job.id}/open", headers=_auth_headers()
        )
        assert open_resp.status_code == 200
        open_body = open_resp.json()
        assert open_body["session_id"] == "session:7"
        assert open_body["block_id"] == "block:7"
        assert open_body["job"]["rex_session_id"] == "session:7"
        assert open_body["job"]["rex_block_id"] == "block:7"

        # Cancel a newly inserted queued job
        queued = memory.create_coding_job(
            agent="agy",
            mode="plan",
            project_path=str(tmp_path),
            prompt="Plan feature",
            status="queued",
        )
        cancel_resp = client.post(
            f"/api/coding/jobs/{queued.id}/cancel", headers=_auth_headers()
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["job"]["status"] == "cancelled"


def test_stop_endpoint_cancels_running_coding_jobs(tmp_path: Path) -> None:
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    settings = _make_settings(tmp_path)
    settings.coding.agy_binary = str(fake_agy)
    app = create_app(
        settings, auth_token=_TEST_TOKEN, start_voice=False, client=_FakeLLMClient()
    )

    with TestClient(app) as client:
        manager = app.state.coding_manager
        job, _ = client.portal.call(
            lambda: manager.start_job(
                agent="agy", mode="edit", project_path=str(tmp_path), prompt="go"
            )
        )
        assert client.post("/api/stop", headers=_auth_headers()).status_code == 200
        jobs = client.get("/api/coding/jobs", headers=_auth_headers()).json()["jobs"]
        assert [(j["id"], j["status"]) for j in jobs] == [(job.id, "cancelled")]


def test_auth_token_is_not_inherited_by_child_processes(monkeypatch) -> None:

    from alfred.main import resolve_auth_token

    monkeypatch.setenv("ALFRED_AUTH_TOKEN", "super-secret")
    assert resolve_auth_token() == "super-secret"
    child = subprocess.run(
        [sys.executable, "-c", "import os; print('ALFRED_AUTH_TOKEN' in os.environ)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert child.stdout.strip() == "False"


def test_chat_withdraws_text_streamed_before_a_tool_call(tmp_path: Path) -> None:
    from alfred.brain.client import ChatChunk

    rounds = [
        [
            ChatChunk(delta_text="Done!"),
            ChatChunk(tool_calls=[ToolCallRequest(id="1", name="get_time", arguments_json="{}")]),
        ],
        [ChatChunk(delta_text="It is noon.")],
    ]

    class _Client(_FakeLLMClient):
        async def stream_chat(self, _messages: Any, **_kwargs: Any) -> Any:
            for chunk in rounds.pop(0):
                yield chunk

    app = create_app(
        _make_settings(tmp_path), auth_token=_TEST_TOKEN, start_voice=False, client=_Client()
    )
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            resp = client.post("/api/chat", headers=_auth_headers(), json={"message": "Time?"})
            assert resp.json()["reply"] == "It is noon."
            assert [ws.receive_json()["type"] for _ in range(6)] == [
                "token_delta",
                "draft_discarded",
                "tool_call",
                "tool_result",
                "token_delta",
                "turn_complete",
            ]


def test_microphone_stays_off_when_the_server_is_replaced(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)

    def run(*, resume: bool, turn_voice: bool | None = None) -> _FakeVoicePipeline:
        pipeline = _FakeVoicePipeline()
        app = create_app(
            settings,
            auth_token=_TEST_TOKEN,
            resume=resume,
            client=_FakeLLMClient(),
            memory=memory,
            agent=_FakeAgent(memory),
            voice_pipeline=pipeline,
        )
        with TestClient(app) as client:
            status = client.get("/api/status", headers=_auth_headers()).json()
            assert status["voice_enabled"] is pipeline.started
            if turn_voice is not None:
                client.post(
                    "/api/voice/toggle", json={"enabled": turn_voice}, headers=_auth_headers()
                )
        return pipeline

    assert run(resume=False, turn_voice=False).started
    assert not run(resume=True).started
    assert not run(resume=True, turn_voice=True).started
    assert run(resume=True, turn_voice=False).started
    # Opening Alfred again turns voice on, and forgets the earlier choice.
    assert run(resume=False).started
    assert run(resume=True).started


def test_piped_token_is_not_visible_to_other_programs() -> None:
    script = (
        "import os, subprocess, sys\n"
        "from alfred.main import read_token_from_stdin\n"
        "token = read_token_from_stdin()\n"
        "listing = subprocess.run(['ps', 'eww', '-p', str(os.getpid())], capture_output=True, text=True)\n"
        "child = subprocess.run(['cat'], capture_output=True, text=True)\n"
        "print(token, token in listing.stdout, repr(child.stdout))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], input="tok-987\nrest\n", capture_output=True, text=True
    )
    assert result.stdout.split() == ["tok-987", "False", "''"], result.stderr


def test_server_refuses_to_start_without_a_piped_token() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import sys; from alfred.main import main; sys.exit(main())"]
        + ["--token-stdin", "--no-voice"],
        input="\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "No auth token" in result.stderr
