"""Tests for the Alfred FastAPI server, WebSocket EventBus, bearer auth, and CLI entrypoint."""

from __future__ import annotations

import asyncio
import inspect
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from alfred.brain.client import SplashClient, SplashStatus, ToolCallRequest
from alfred.brain.memory import ActionLogEntry, MemoryStore
from alfred.config import Settings
from alfred.main import main as server_main
from alfred.main import validate_loopback_host
from alfred.server import EventBus, create_app
from alfred.server.api import _verify_token
from alfred.tools.safety import ConfirmationManager
from alfred.voice.pipeline import VoiceState

_TEST_TOKEN = "test-loopback-token-12345"


def _auth_headers(token: str = _TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_settings(tmp_path: Path, splash_port: int | None = None) -> Settings:
    settings = Settings(data_dir=str(tmp_path / "data"))
    if splash_port is not None:
        settings.splash.base_url = f"http://127.0.0.1:{splash_port}/v1"
        settings.splash.timeout_seconds = 1.0
    return settings


class _FakeSplashClient:
    def __init__(self, status: SplashStatus | None = None) -> None:
        self.status = status or SplashStatus(
            online=True,
            model="Qwen4-35B-A3B",
            vision=True,
            reasoning_efforts=["low", "high", "xhigh"],
        )
        self.closed = False

    async def check_health(self) -> SplashStatus:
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

    async def run_turn(
        self,
        user_text: str,
        *,
        input_source: str = "text",
        session_id: str | None = None,
        on_delta: Any = None,
        on_reasoning_delta: Any = None,
        on_tool_call: Any = None,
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
        client=_FakeSplashClient(),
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
        assert body["splash"]["online"] is True
        assert body["splash"]["model"] == "Qwen4-35B-A3B"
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
        client=_FakeSplashClient(),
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
                result_holder["outcome"] = await confirm_mgr.request(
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
            assert voice.interrupt_calls == [VoiceState.IDLE]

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


def test_status_reports_splash_offline_cleanly(tmp_path: Path) -> None:
    dead_port = _unused_loopback_port()
    settings = _make_settings(tmp_path, splash_port=dead_port)
    real_client = SplashClient(settings)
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
        assert payload["splash"]["online"] is False
        assert payload["splash"]["error"]


def test_chat_streams_ws_events_and_confirm_click_resolves_atomically(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    memory = MemoryStore(settings.db_path)
    agent = _FakeAgent(memory)
    confirm_mgr = ConfirmationManager(timeout_seconds=10.0)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_FakeSplashClient(),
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
                outcome["val"] = await confirm_mgr.request(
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
        client=_FakeSplashClient(),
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
        client=_FakeSplashClient(),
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
        assert voice.interrupt_calls == [VoiceState.IDLE]
