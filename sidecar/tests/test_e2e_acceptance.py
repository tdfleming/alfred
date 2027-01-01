"""End-to-end 12-behavior acceptance suite for Alfred (Spec Section 5.8)."""

from __future__ import annotations

import asyncio
import io
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from alfred.brain.client import ChatChunk, SplashClient, SplashStatus, ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.config import Settings
from alfred.server import create_app
from alfred.tools.eyes import DisplayGeometry
from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE
from alfred.voice.pipeline import VoiceState
from alfred.voice.wake import parse_voice_confirmation

_TEST_TOKEN = "e2e-acceptance-token-12345"


def _auth_headers(token: str = _TEST_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_settings(tmp_path: Path, *, splash_url: str | None = None) -> Settings:
    settings = Settings(data_dir=str(tmp_path / "alfred_data"))
    if splash_url is not None:
        settings.splash.base_url = splash_url
        settings.splash.timeout_seconds = 1.0
    return settings


def _make_jpeg_bytes(width: int = 32, height: int = 32) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(24, 96, 180)).save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _make_audio_frame(duration_ms: float, amplitude: float) -> np.ndarray:
    samples = int(round(CAPTURE_SAMPLE_RATE * duration_ms / 1000.0))
    return np.full(samples, amplitude, dtype=np.float32)


def _feed_voice_utterance(pipeline: Any, *, speech_ms: float = 220.0, amplitude: float = 0.12) -> None:
    """Push enough speech and trailing silence frames to trigger SpeechSegmenter."""
    chunks = max(1, int(round(speech_ms / 20.0)))
    for _ in range(chunks):
        pipeline.handle_audio_frame(_make_audio_frame(20.0, amplitude), rms=amplitude)
    for _ in range(40):
        pipeline.handle_audio_frame(_make_audio_frame(20.0, 0.001), rms=0.001)


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


class _StubSplashClient:
    """Deterministic SplashClient double recording chat/vision invocations."""

    def __init__(
        self,
        *,
        chat_handler: Callable[[dict[str, Any]], list[ChatChunk]] | None = None,
        vision_handler: Callable[[dict[str, Any]], str] | None = None,
        status: SplashStatus | None = None,
    ) -> None:
        self._chat_handler = chat_handler
        self._vision_handler = vision_handler
        self.status = status or SplashStatus(
            online=True,
            model="Qwen4-35B-A3B",
            vision=True,
            reasoning_efforts=["low", "high", "xhigh"],
        )
        self.chat_calls: list[dict[str, Any]] = []
        self.vision_calls: list[dict[str, Any]] = []
        self.closed = False

    async def check_health(self) -> SplashStatus:
        return self.status

    async def aclose(self) -> None:
        self.closed = True

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        effort: str = "low",
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[ChatChunk]:
        call = {
            "messages": messages,
            "effort": effort,
            "tools": tools,
            "temperature": temperature,
            "cancel_event": cancel_event,
        }
        self.chat_calls.append(call)
        chunks = (
            self._chat_handler(call)
            if self._chat_handler is not None
            else [ChatChunk(delta_text="Very good, "), ChatChunk(delta_text="sir.")]
        )
        for chunk in chunks:
            if cancel_event is not None and cancel_event.is_set():
                break
            yield chunk
            await asyncio.sleep(0)

    async def complete_vision(
        self,
        prompt: str,
        images_jpeg: list[bytes],
        *,
        system_prompt: str | None = None,
        effort: str = "low",
        max_tokens: int | None = None,
    ) -> str:
        call = {
            "prompt": prompt,
            "images_jpeg": images_jpeg,
            "system_prompt": system_prompt,
            "effort": effort,
            "max_tokens": max_tokens,
        }
        self.vision_calls.append(call)
        if self._vision_handler is not None:
            return self._vision_handler(call)
        return "Screen shows a terminal window."


class _FakeAudioIO:
    """In-memory full-duplex AudioIO test double."""

    def __init__(self, *, aec_active: bool = True) -> None:
        self.aec_active = aec_active
        self.on_frame: Any = None
        self.capture_started = False
        self.played: list[tuple[np.ndarray, int]] = []
        self.stop_playback_calls = 0
        self.playing = False

    def start_capture(self, on_frame: Any) -> None:
        self.on_frame = on_frame
        self.capture_started = True

    def stop_capture(self) -> None:
        self.capture_started = False
        self.on_frame = None

    def play_pcm(self, pcm_f32: np.ndarray, sample_rate: int) -> None:
        self.played.append((pcm_f32.copy(), sample_rate))

    def stop_playback(self) -> None:
        self.stop_playback_calls += 1
        self.playing = False

    def is_playing(self) -> bool:
        return self.playing


class _FakeSTT:
    """Deterministic STT stub yielding queued transcripts."""

    def __init__(self, transcripts: list[str]) -> None:
        self._transcripts = list(transcripts)
        self.calls: list[tuple[int, int]] = []

    def transcribe(self, pcm_f32: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> str:
        self.calls.append((int(pcm_f32.size), sample_rate))
        return self._transcripts.pop(0) if self._transcripts else ""


class _FakeTTS:
    """Deterministic TTS stub with optional blocking/cancellation support."""

    def __init__(self, *, block_until_stop: bool = False) -> None:
        self.synthesized: list[str] = []
        self.stop_calls = 0
        self.block_until_stop = block_until_stop
        self._cancel_event = threading.Event()
        self.started_event = threading.Event()

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        self.synthesized.append(text)
        if self.block_until_stop:
            self._cancel_event.clear()
            self.started_event.set()
            if self._cancel_event.wait(timeout=3.0):
                return np.zeros(0, dtype=np.float32), 22050
        return np.full(220, 0.2, dtype=np.float32), 22050

    def stop(self) -> None:
        self.stop_calls += 1
        self._cancel_event.set()


def test_01_splash_online_vision_and_graceful_offline_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behavior 1: Splash online/vision badge and graceful HTTP 200 offline status."""
    splash_online = True
    models_payload = {
        "object": "list",
        "data": [
            {
                "id": "Qwen4-35B-A3B",
                "vision": True,
                "input_modalities": ["text", "image", "pdf"],
                "reasoning": {"efforts": ["low", "high", "xhigh"]},
            }
        ],
    }

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        if not splash_online:
            raise httpx.ConnectError("Connection refused", request=request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=models_payload)
        return httpx.Response(404)

    transport = httpx.MockTransport(_transport_handler)

    class _MockAsyncClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("alfred.brain.client.httpx.AsyncClient", _MockAsyncClient)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = int(sock.getsockname()[1])

    settings = _make_settings(tmp_path, splash_url=f"http://127.0.0.1:{unused_port}/v1")
    app = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False)

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            online_resp = client.get("/api/status", headers=_auth_headers())
            assert online_resp.status_code == 200
            online_body = online_resp.json()
            assert online_body["splash"]["online"] is True
            assert online_body["splash"]["model"] == "Qwen4-35B-A3B"
            assert online_body["splash"]["vision"] is True
            assert online_body["splash"]["reasoning_efforts"] == ["low", "high", "xhigh"]

            ws_online = ws.receive_json()
            assert ws_online["type"] == "splash_status"
            assert ws_online["payload"]["online"] is True
            assert ws_online["payload"]["vision"] is True

            # Simulate Splash stopping and confirm Alfred reports offline cleanly.
            splash_online = False

            offline_resp = client.get("/api/status", headers=_auth_headers())
            assert offline_resp.status_code == 200
            offline_body = offline_resp.json()
            assert offline_body["splash"]["online"] is False
            assert offline_body["splash"]["vision"] is False
            assert offline_body["splash"]["error"]

            ws_offline = ws.receive_json()
            assert ws_offline["type"] == "splash_status"
            assert ws_offline["payload"]["online"] is False

            chat_offline = client.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "Are you there?"},
            )
            assert chat_offline.status_code == 200
            assert "offline" in chat_offline.json()["reply"].lower()


def test_02_persona_streaming_and_memory_persistence_across_restart(tmp_path: Path) -> None:
    """Behavior 2: Persona prompt, token_delta streaming, and memory persistence across restart."""
    settings = _make_settings(tmp_path)

    def _chat_turn_1(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "user":
            return [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(
                            id="call_mem_1",
                            name="remember_fact",
                            arguments_json=json.dumps({"content": "Prefers dark mode"}),
                        )
                    ]
                )
            ]
        return [
            ChatChunk(delta_text="Certainly, sir. "),
            ChatChunk(delta_text="I will remember that you prefer dark mode."),
        ]

    splash_1 = _StubSplashClient(chat_handler=_chat_turn_1)
    app_1 = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False, client=splash_1)

    with TestClient(app_1) as client_1:
        with client_1.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            resp_1 = client_1.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "Remember that I prefer dark mode."},
            )
            assert resp_1.status_code == 200
            body_1 = resp_1.json()
            session_id = body_1["session_id"]
            assert "dark mode" in body_1["reply"].lower()

            events = [ws.receive_json() for _ in range(4)]
            assert [e["type"] for e in events] == [
                "tool_call",
                "token_delta",
                "token_delta",
                "turn_complete",
            ]
            assert events[0]["payload"]["name"] == "remember_fact"
            assert events[1]["payload"]["delta"] == "Certainly, sir. "
            assert events[2]["payload"]["delta"] == "I will remember that you prefer dark mode."

        system_msg_1 = splash_1.chat_calls[0]["messages"][0]["content"]
        assert settings.persona.strip() in system_msg_1
        mems_1 = client_1.get("/api/memory", headers=_auth_headers()).json()["memories"]
        assert [m["content"] for m in mems_1] == ["Prefers dark mode"]

    # Simulate sidecar restart by reopening MemoryStore and building a fresh FastAPI app.
    reopened_memory = MemoryStore(settings.db_path)
    assert [m.content for m in reopened_memory.list_memories()] == ["Prefers dark mode"]
    assert len(reopened_memory.get_messages(session_id)) == 2

    splash_2 = _StubSplashClient(
        chat_handler=lambda _call: [ChatChunk(delta_text="You prefer dark mode, sir.")]
    )
    app_2 = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=splash_2,
        memory=reopened_memory,
    )

    with TestClient(app_2) as client_2:
        mems_2 = client_2.get("/api/memory", headers=_auth_headers()).json()["memories"]
        assert [m["content"] for m in mems_2] == ["Prefers dark mode"]

        resp_2 = client_2.post(
            "/api/chat",
            headers=_auth_headers(),
            json={"message": "What theme do I prefer?", "session_id": session_id},
        )
        assert resp_2.status_code == 200
        assert resp_2.json()["reply"] == "You prefer dark mode, sir."

        prompt_msgs = splash_2.chat_calls[0]["messages"]
        assert prompt_msgs[0]["role"] == "system"
        assert "Prefers dark mode" in prompt_msgs[0]["content"]
        assert any(
            m["role"] == "user" and m["content"] == "Remember that I prefer dark mode."
            for m in prompt_msgs
        )


def test_03_effort_switch_reflected_in_splash_requests(tmp_path: Path) -> None:
    """Behavior 3: Reasoning effort routing and manual mode switches reach SplashClient."""
    settings = _make_settings(tmp_path)
    splash = _StubSplashClient(chat_handler=lambda _call: [ChatChunk(delta_text="Acknowledged.")])
    app = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False, client=splash)

    with TestClient(app) as client:
        # Auto mode: simple text -> low; deep/coding text -> high; voice -> low.
        assert client.post(
            "/api/chat", headers=_auth_headers(), json={"message": "What time is it?"}
        ).status_code == 200
        assert client.post(
            "/api/chat",
            headers=_auth_headers(),
            json={"message": "Please refactor this Python module and debug the stack trace."},
        ).status_code == 200
        assert client.post(
            "/api/chat",
            headers=_auth_headers(),
            json={
                "message": "Please refactor this Python module and debug the stack trace.",
                "input_source": "voice",
            },
        ).status_code == 200
        assert [c["effort"] for c in splash.chat_calls] == ["low", "high", "low"]

        for mode in ("low", "high", "xhigh"):
            res = client.post(
                "/api/config/effort", headers=_auth_headers(), json={"mode": mode}
            )
            assert res.status_code == 200
            assert res.json() == {"effort_mode": mode}
            assert client.get("/api/status", headers=_auth_headers()).json()["effort_mode"] == mode
            assert client.post(
                "/api/chat",
                headers=_auth_headers(),
                json={"message": "Please refactor this Python module."},
            ).status_code == 200

        assert [c["effort"] for c in splash.chat_calls[3:]] == ["low", "high", "xhigh"]

        assert client.post(
            "/api/config/effort", headers=_auth_headers(), json={"mode": "auto"}
        ).json() == {"effort_mode": "auto"}


def test_04_fuzzy_wake_word_followup_window_and_voice_listen_trigger(tmp_path: Path) -> None:
    """Behavior 4: Fuzzy wake words, 5s follow-up window without wake word, and /api/voice/listen."""
    settings = _make_settings(tmp_path)
    assert settings.voice.followup_seconds == 5.0

    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(
        [
            "Hey Alfred, what time is it",
            "tell me a quick joke",
            "Alfrad, open Notes",
            "check permissions",
        ]
    )
    tts = _FakeTTS()
    seen_turns: list[str] = []

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        seen_turns.append(call["messages"][-1]["content"].split("\n\n(Spoken request:")[0])
        return [ChatChunk(delta_text="Very good, sir.")]

    splash = _StubSplashClient(chat_handler=_chat_handler)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=True,
        client=splash,
        audio_io=audio,
        stt=stt,
        tts=tts,
    )

    with TestClient(app) as client:
        pipeline = app.state.voice_pipeline
        assert pipeline is not None
        assert pipeline.state == VoiceState.IDLE

        # 1. Exact/greeting wake word in IDLE triggers turn and opens 5s follow-up LISTENING window.
        _feed_voice_utterance(pipeline)
        _wait_until(lambda: len(seen_turns) == 1 and pipeline.state == VoiceState.LISTENING)
        assert seen_turns[0] == "what time is it"

        # 2. Follow-up utterance WITHOUT wake word succeeds while in the 5s follow-up window.
        _feed_voice_utterance(pipeline)
        _wait_until(lambda: len(seen_turns) == 2 and pipeline.state == VoiceState.LISTENING)
        assert seen_turns[1] == "tell me a quick joke"

        # 3. Return to IDLE, then verify fuzzy wake variant ("Alfrad") activates.
        assert pipeline.interrupt(VoiceState.IDLE) is True
        assert pipeline.state == VoiceState.IDLE
        _feed_voice_utterance(pipeline)
        _wait_until(lambda: len(seen_turns) == 3 and pipeline.state == VoiceState.LISTENING)
        assert seen_turns[2] == "open Notes"

        # 4. Return to IDLE, then verify POST /api/voice/listen (Option+Space path) triggers LISTENING.
        assert pipeline.interrupt(VoiceState.IDLE) is True
        listen_resp = client.post("/api/voice/listen", headers=_auth_headers())
        assert listen_resp.status_code == 200
        assert listen_resp.json()["state"] == "listening"
        assert pipeline.state == VoiceState.LISTENING

        _feed_voice_utterance(pipeline)
        _wait_until(lambda: len(seen_turns) == 4 and pipeline.state == VoiceState.LISTENING)
        assert seen_turns[3] == "check permissions"


def test_05_aec_barge_in_ignores_short_noise_and_interrupts_on_sustained_speech(
    tmp_path: Path,
) -> None:
    """Behavior 5: AEC barge-in ignores <200ms noise, interrupts >=200ms speech, and rejects ambiguous confirms."""
    settings = _make_settings(tmp_path)
    settings.voice.barge_in_min_speech_ms = 200

    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(["tell me a story", "actually stop and check time", "maybe later"])
    tts = _FakeTTS(block_until_stop=True)
    turns: list[str] = []

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        turns.append(call["messages"][-1]["content"].split("\n\n(Spoken request:")[0])
        if len(turns) == 1:
            return [ChatChunk(delta_text="Once upon a time in London, ")]
        return [ChatChunk(delta_text="Understood.")]

    splash = _StubSplashClient(chat_handler=_chat_handler)
    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=True,
        client=splash,
        audio_io=audio,
        stt=stt,
        tts=tts,
    )

    with TestClient(app) as client:
        pipeline = app.state.voice_pipeline
        assert pipeline is not None
        assert client.get("/api/status", headers=_auth_headers()).json()["aec_active"] is True

        # Trigger speaking state via voice listen + first utterance.
        assert client.post("/api/voice/listen", headers=_auth_headers()).status_code == 200
        _feed_voice_utterance(pipeline)
        assert tts.started_event.wait(timeout=3.0)
        _wait_until(lambda: pipeline.state == VoiceState.SPEAKING)

        # <200ms noise burst must NOT interrupt TTS playback.
        pipeline.handle_audio_frame(_make_audio_frame(120.0, 0.15), rms=0.15)
        pipeline.handle_audio_frame(_make_audio_frame(40.0, 0.001), rms=0.001)
        assert audio.stop_playback_calls == 0
        assert tts.stop_calls == 0
        assert pipeline.state == VoiceState.SPEAKING

        # >=200ms sustained speech MUST barge in and interrupt TTS.
        pipeline.handle_audio_frame(_make_audio_frame(100.0, 0.15), rms=0.15)
        pipeline.handle_audio_frame(_make_audio_frame(120.0, 0.15), rms=0.15)
        assert audio.stop_playback_calls >= 1
        assert tts.stop_calls >= 1
        assert pipeline.state == VoiceState.LISTENING

        # Trailing silence completes the barge-in utterance and routes it to the agent.
        for _ in range(40):
            pipeline.handle_audio_frame(_make_audio_frame(20.0, 0.001), rms=0.001)
        _wait_until(lambda: len(turns) == 2)
        assert turns[1].startswith("actually stop and check time")

        # Ambiguous voice confirmation ("maybe later") never approves a pending confirmation.
        assert parse_voice_confirmation("maybe later", destructive=True) is None
        assert parse_voice_confirmation("yeah", destructive=True) is None
        tts.block_until_stop = False
        confirm_mgr = app.state.confirm_mgr
        req_ready = threading.Event()
        orig_on_req = confirm_mgr.on_request

        async def _wrapped_on_req(req: Any) -> None:
            if orig_on_req is not None:
                await orig_on_req(req)
            req_ready.set()

        confirm_mgr.on_request = _wrapped_on_req
        outcome: dict[str, Any] = {}
        loop = asyncio.new_event_loop()
        worker = threading.Thread(
            target=lambda: outcome.update(
                res=loop.run_until_complete(
                    confirm_mgr.request(
                        tool_name="delete_file",
                        summary="Delete important.txt",
                        destructive=True,
                        request_id="req-ambig-1",
                    )
                )
            ),
            daemon=True,
        )
        worker.start()
        assert req_ready.wait(timeout=2.0)
        _wait_until(lambda: pipeline.state == VoiceState.AWAITING_CONFIRMATION)

        _feed_voice_utterance(pipeline)
        _wait_until(lambda: len(stt.calls) >= 3)
        time.sleep(0.05)
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        assert "res" not in outcome

        assert client.post("/api/stop", headers=_auth_headers()).status_code == 200
        worker.join(timeout=2.0)
        loop.close()
        assert outcome["res"] == (False, "cancelled")


def test_06_safe_tool_auto_exec_and_audit_log(tmp_path: Path) -> None:
    """Behavior 6: Safe-tier tool auto-executes without confirmation and logs to actions.log and /api/logs."""
    settings = _make_settings(tmp_path)

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "user":
            return [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(id="call_safe_1", name="get_time", arguments_json="{}")
                    ]
                )
            ]
        return [ChatChunk(delta_text="Checked the local time, sir.")]

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_StubSplashClient(chat_handler=_chat_handler),
    )

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            resp = client.post(
                "/api/chat", headers=_auth_headers(), json={"message": "What time is it?"}
            )
            assert resp.status_code == 200
            assert resp.json()["reply"] == "Checked the local time, sir."

            events = [ws.receive_json() for _ in range(3)]
            event_types = [e["type"] for e in events]
            assert "confirm_request" not in event_types
            assert event_types == ["tool_call", "token_delta", "turn_complete"]
            assert events[0]["payload"]["name"] == "get_time"

        assert settings.actions_log_path.exists()
        jsonl_records = [
            json.loads(line)
            for line in settings.actions_log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(jsonl_records) == 1
        assert jsonl_records[0]["tool_name"] == "get_time"
        assert jsonl_records[0]["safety_tier"] == "safe"
        assert jsonl_records[0]["decision"] == "auto_allowed"
        assert jsonl_records[0]["status"] == "ok"

        logs_resp = client.get("/api/logs?limit=10", headers=_auth_headers())
        assert logs_resp.status_code == 200
        logs = logs_resp.json()["logs"]
        assert len(logs) == 1
        assert logs[0]["tool_name"] == "get_time"
        assert logs[0]["decision"] == "auto_allowed"


def test_07_confirm_tool_ui_click_and_voice_first_writer_wins(tmp_path: Path) -> None:
    """Behavior 7: Confirm-tier tool pauses and resolves atomically via UI click or voice (first-writer-wins)."""
    # Part A: UI click resolves first; subsequent voice or UI resolution returns False.
    settings_a = _make_settings(tmp_path / "ui_wins")

    def _note_chat(title: str, content: str) -> Callable[[dict[str, Any]], list[ChatChunk]]:
        def _handler(call: dict[str, Any]) -> list[ChatChunk]:
            last_msg = call["messages"][-1]
            if last_msg["role"] == "user":
                return [
                    ChatChunk(
                        tool_calls=[
                            ToolCallRequest(
                                id=f"call_{title}",
                                name="write_note",
                                arguments_json=json.dumps({"title": title, "content": content}),
                            )
                        ]
                    )
                ]
            return [ChatChunk(delta_text=f"Saved note {title}.")]

        return _handler

    app_a = create_app(
        settings_a,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_StubSplashClient(chat_handler=_note_chat("meeting", "Action items")),
    )

    with TestClient(app_a) as client_a:
        with client_a.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            chat_holder: dict[str, Any] = {}
            worker = threading.Thread(
                target=lambda: chat_holder.update(
                    resp=client_a.post(
                        "/api/chat",
                        headers=_auth_headers(),
                        json={"message": "Write meeting note"},
                    )
                ),
                daemon=True,
            )
            worker.start()

            ev_tool = ws.receive_json()
            assert ev_tool["type"] == "tool_call"
            ev_req = ws.receive_json()
            assert ev_req["type"] == "confirm_request"
            req_id = ev_req["payload"]["request_id"]

            # Tool must stay paused until confirmed.
            assert not (settings_a.notes_dir / "meeting.md").exists()

            click_res = client_a.post(
                "/api/confirm",
                headers=_auth_headers(),
                json={"request_id": req_id, "approved": True},
            )
            assert click_res.status_code == 200
            assert click_res.json()["resolved"] is True

            # Second writer (voice or duplicate click) must lose first-writer-wins race.
            assert app_a.state.confirm_mgr.resolve(req_id, False, "voice") is False
            second_click = client_a.post(
                "/api/confirm",
                headers=_auth_headers(),
                json={"request_id": req_id, "approved": False},
            )
            assert second_click.json()["resolved"] is False

            ev_resolved = ws.receive_json()
            assert ev_resolved["type"] == "confirm_resolved"
            assert ev_resolved["payload"] == {
                "request_id": req_id,
                "approved": True,
                "source": "ui_click",
            }
            worker.join(timeout=3.0)
            assert chat_holder["resp"].status_code == 200
            assert (settings_a.notes_dir / "meeting.md").read_text(encoding="utf-8") == "Action items"

    # Part B: Voice confirmation resolves first; subsequent UI click returns False.
    settings_b = _make_settings(tmp_path / "voice_wins")
    audio_b = _FakeAudioIO(aec_active=True)
    stt_b = _FakeSTT(["yes, allow"])
    tts_b = _FakeTTS()
    app_b = create_app(
        settings_b,
        auth_token=_TEST_TOKEN,
        start_voice=True,
        client=_StubSplashClient(chat_handler=_note_chat("voice-note", "Confirmed via voice")),
        audio_io=audio_b,
        stt=stt_b,
        tts=tts_b,
    )

    with TestClient(app_b) as client_b:
        pipeline_b = app_b.state.voice_pipeline
        assert pipeline_b is not None

        with client_b.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            chat_holder_b: dict[str, Any] = {}
            worker_b = threading.Thread(
                target=lambda: chat_holder_b.update(
                    resp=client_b.post(
                        "/api/chat",
                        headers=_auth_headers(),
                        json={"message": "Write voice note"},
                    )
                ),
                daemon=True,
            )
            worker_b.start()

            ev_tool = ws.receive_json()
            assert ev_tool["type"] == "tool_call"
            ev_req = ws.receive_json()
            assert ev_req["type"] == "confirm_request"
            req_id_b = ev_req["payload"]["request_id"]

            _wait_until(lambda: pipeline_b.state == VoiceState.AWAITING_CONFIRMATION)
            _feed_voice_utterance(pipeline_b)

            resolved_payload: dict[str, Any] | None = None
            for _ in range(10):
                ev = ws.receive_json()
                if ev["type"] == "confirm_resolved":
                    resolved_payload = ev["payload"]
                    break
            assert resolved_payload == {
                "request_id": req_id_b,
                "approved": True,
                "source": "voice",
            }

            late_click = client_b.post(
                "/api/confirm",
                headers=_auth_headers(),
                json={"request_id": req_id_b, "approved": False},
            )
            assert late_click.status_code == 200
            assert late_click.json()["resolved"] is False

            worker_b.join(timeout=3.0)
            assert chat_holder_b["resp"].status_code == 200
            assert (
                settings_b.notes_dir / "voice-note.md"
            ).read_text(encoding="utf-8") == "Confirmed via voice"


def test_08_blocked_tier_refuses_credentials_secret_paths_symlinks_and_sudo(
    tmp_path: Path,
) -> None:
    """Behavior 8: Blocked tier hard-refuses credentials, denied paths/symlinks, and sudo/catastrophic shell."""
    settings = _make_settings(tmp_path)
    secret_env = tmp_path / ".env"
    secret_env.write_text("API_KEY=super_secret_do_not_read\n", encoding="utf-8")
    symlink_path = tmp_path / "innocent_readme.txt"
    symlink_path.symlink_to(secret_env)

    blocked_calls = [
        ToolCallRequest(
            id="blk_1",
            name="type_text",
            arguments_json=json.dumps({"text": "sk-ant-api03-1234567890abcdef1234567890"}),
        ),
        ToolCallRequest(
            id="blk_2",
            name="read_file",
            arguments_json=json.dumps({"path": "~/.ssh/id_rsa"}),
        ),
        ToolCallRequest(
            id="blk_3",
            name="read_file",
            arguments_json=json.dumps({"path": str(symlink_path)}),
        ),
        ToolCallRequest(
            id="blk_4",
            name="run_shell",
            arguments_json=json.dumps({"command": "sudo cat /etc/shadow"}),
        ),
        ToolCallRequest(
            id="blk_5",
            name="run_shell",
            arguments_json=json.dumps({"command": "rm -rf /"}),
        ),
    ]
    tool_outputs: list[dict[str, Any]] = []
    call_idx = [0]

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "tool":
            tool_outputs.append(json.loads(last_msg["content"]))
            return [ChatChunk(delta_text="Action refused by safety policy.")]
        tc = blocked_calls[call_idx[0]]
        call_idx[0] += 1
        return [ChatChunk(tool_calls=[tc])]

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=False,
        client=_StubSplashClient(chat_handler=_chat_handler),
    )

    with TestClient(app) as client:
        confirm_requests: list[Any] = []
        orig_on_req = app.state.confirm_mgr.on_request

        async def _spy_confirm(req: Any) -> None:
            confirm_requests.append(req)
            if orig_on_req is not None:
                await orig_on_req(req)

        app.state.confirm_mgr.on_request = _spy_confirm

        for i in range(len(blocked_calls)):
            resp = client.post(
                "/api/chat", headers=_auth_headers(), json={"message": f"Blocked op {i}"}
            )
            assert resp.status_code == 200
            assert resp.json()["reply"] == "Action refused by safety policy."

        assert confirm_requests == []
        assert len(tool_outputs) == len(blocked_calls)
        assert all(out.get("status") == "blocked" for out in tool_outputs)
        assert all("super_secret_do_not_read" not in json.dumps(out) for out in tool_outputs)

        logs = client.get("/api/logs?limit=20", headers=_auth_headers()).json()["logs"]
        assert len(logs) == len(blocked_calls)
        assert all(entry["decision"] == "blocked" and entry["status"] == "blocked" for entry in logs)
        assert "sk-ant-" not in settings.actions_log_path.read_text(encoding="utf-8")


def test_09_emergency_stop_aborts_chat_tts_and_pending_confirmations(tmp_path: Path) -> None:
    """Behavior 9: POST /api/stop halts active generation, TTS playback, and pending confirmations."""
    settings = _make_settings(tmp_path)
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT([])
    tts = _FakeTTS(block_until_stop=True)

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "user":
            return [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(
                            id="call_stop_1",
                            name="run_shell",
                            arguments_json=json.dumps({"command": "echo working"}),
                        )
                    ]
                )
            ]
        return [ChatChunk(delta_text="Should not complete")]

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=True,
        client=_StubSplashClient(chat_handler=_chat_handler),
        audio_io=audio,
        stt=stt,
        tts=tts,
    )

    with TestClient(app) as client:
        pipeline = app.state.voice_pipeline
        runtime = app.state.runtime
        assert pipeline is not None

        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            # Start active TTS speaking on the server's loop.
            speak_fut = asyncio.run_coroutine_threadsafe(
                pipeline.speak_stream(["Speaking a long response that will be interrupted."]),
                runtime._loop,
            )
            assert tts.started_event.wait(timeout=2.0)

            # Start an active chat turn that enters a pending confirmation.
            chat_holder: dict[str, Any] = {}
            worker = threading.Thread(
                target=lambda: chat_holder.update(
                    resp=client.post(
                        "/api/chat",
                        headers=_auth_headers(),
                        json={"message": "Run shell command"},
                    )
                ),
                daemon=True,
            )
            worker.start()

            seen_confirm = False
            for _ in range(10):
                ev = ws.receive_json()
                if ev["type"] == "confirm_request":
                    seen_confirm = True
                    break
            assert seen_confirm

            stop_resp = client.post("/api/stop", headers=_auth_headers())
            assert stop_resp.status_code == 200
            stop_body = stop_resp.json()
            assert stop_body["state"] == "stopped"
            assert stop_body["cancelled_confirmations"] >= 1

            worker.join(timeout=3.0)
            speak_fut.result(timeout=2.0)
            assert chat_holder["resp"].status_code == 200
            assert chat_holder["resp"].json()["cancelled"] is True
            assert tts.stop_calls >= 1
            assert audio.stop_playback_calls >= 1

            post_stop_events = [ws.receive_json() for _ in range(4)]
            types = [e["type"] for e in post_stop_events]
            assert "confirm_resolved" in types
            assert "state_changed" in types
            resolved_ev = next(e for e in post_stop_events if e["type"] == "confirm_resolved")
            assert resolved_ev["payload"]["approved"] is False
            assert resolved_ev["payload"]["source"] == "cancelled"
            stopped_ev = next(
                e
                for e in post_stop_events
                if e["type"] == "state_changed" and e["payload"].get("state") == "stopped"
            )
            assert stopped_ev["payload"]["state"] == "stopped"


def test_10_eyes_inspect_hide_ack_capture_restore(tmp_path: Path) -> None:
    """Behavior 10: Eyes inspect executes hide_for_capture -> /api/window/capture-ack -> capture -> restore_after_capture."""
    settings = _make_settings(tmp_path)
    timeline: list[str] = []
    jpeg_bytes = _make_jpeg_bytes()

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "user":
            return [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(
                            id="call_eye_1",
                            name="take_screenshot",
                            arguments_json=json.dumps({"question": "What is on my screen?"}),
                        )
                    ]
                )
            ]
        tool_result = json.loads(last_msg["content"])
        return [ChatChunk(delta_text=f"Screen check: {tool_result['description']}")]

    splash = _StubSplashClient(
        chat_handler=_chat_handler,
        vision_handler=lambda _call: "VS Code with pytest output.",
    )
    app = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False, client=splash)

    eyes_provider = app.state.agent.registry.tools["take_screenshot"].handler.__self__
    eyes_provider.hide_delay_seconds = 0.0

    def _spy_capture() -> tuple[bytes, DisplayGeometry]:
        timeline.append("capture")
        return jpeg_bytes, DisplayGeometry(
            display_id=1, origin_x=0.0, origin_y=0.0, width=1728.0, height=1117.0, scale=2.0
        )

    eyes_provider._capture_fn = _spy_capture

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            chat_holder: dict[str, Any] = {}
            worker = threading.Thread(
                target=lambda: chat_holder.update(
                    resp=client.post(
                        "/api/chat",
                        headers=_auth_headers(),
                        json={"message": "What's on my screen?"},
                    )
                ),
                daemon=True,
            )
            worker.start()

            seen_events: list[str] = []
            while True:
                ev = ws.receive_json()
                seen_events.append(ev["type"])
                if ev["type"] == "hide_for_capture":
                    timeline.append("hide_ws")
                    ack = client.post("/api/window/capture-ack", headers=_auth_headers())
                    assert ack.status_code == 200
                    assert ack.json() == {"acked": True}
                elif ev["type"] == "restore_after_capture":
                    timeline.append("restore_ws")
                elif ev["type"] == "turn_complete":
                    break

            worker.join(timeout=3.0)
            assert chat_holder["resp"].status_code == 200
            assert chat_holder["resp"].json()["reply"] == "Screen check: VS Code with pytest output."
            assert timeline == ["hide_ws", "capture", "restore_ws"]
            assert len(splash.vision_calls) == 1
            assert splash.vision_calls[0]["images_jpeg"] == [jpeg_bytes]


def test_11_eyes_visual_act_retina_negative_origin_confirm_and_5_step_cap(
    tmp_path: Path,
) -> None:
    """Behavior 11: Eyes visual_click maps Retina/negative-origin coords, confirms each click, and caps at 5 steps."""
    settings = _make_settings(tmp_path)
    jpeg_bytes = _make_jpeg_bytes()
    tool_results: list[dict[str, Any]] = []

    def _chat_handler(call: dict[str, Any]) -> list[ChatChunk]:
        last_msg = call["messages"][-1]
        if last_msg["role"] == "user":
            return [
                ChatChunk(
                    tool_calls=[
                        ToolCallRequest(
                            id="call_vclick_1",
                            name="visual_click",
                            arguments_json=json.dumps({"goal": "Click Submit button"}),
                        )
                    ]
                )
            ]
        payload = json.loads(last_msg["content"])
        tool_results.append(payload)
        return [ChatChunk(delta_text=f"Stopped with status {payload['status']}.")]

    splash = _StubSplashClient(
        chat_handler=_chat_handler,
        vision_handler=lambda _call: json.dumps(
            {"action": "click", "x": 500, "y": 250, "label": "Submit"}
        ),
    )
    app = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False, client=splash)

    eyes_provider = app.state.agent.registry.tools["visual_click"].handler.__self__
    eyes_provider.hide_delay_seconds = 0.0
    eyes_provider.settle_delay_seconds = 0.0
    clicks: list[tuple[float, float, str]] = []

    eyes_provider._capture_fn = lambda: (
        jpeg_bytes,
        DisplayGeometry(
            display_id=2, origin_x=-1920.0, origin_y=0.0, width=1920.0, height=1080.0, scale=2.0
        ),
    )
    eyes_provider._click_fn = lambda x, y, action: clicks.append((x, y, action)) or {"ok": True}

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={_TEST_TOKEN}") as ws:
            chat_holder: dict[str, Any] = {}
            worker = threading.Thread(
                target=lambda: chat_holder.update(
                    resp=client.post(
                        "/api/chat",
                        headers=_auth_headers(),
                        json={"message": "Click Submit"},
                    )
                ),
                daemon=True,
            )
            worker.start()

            confirmed_requests: list[dict[str, Any]] = []
            while True:
                ev = ws.receive_json()
                if ev["type"] == "hide_for_capture":
                    client.post("/api/window/capture-ack", headers=_auth_headers())
                elif ev["type"] == "confirm_request":
                    payload = ev["payload"]
                    confirmed_requests.append(payload)
                    assert payload["args_redacted"]["x"] == -960.0
                    assert payload["args_redacted"]["y"] == 270.0
                    assert payload["args_redacted"]["display_id"] == 2
                    ack = client.post(
                        "/api/confirm",
                        headers=_auth_headers(),
                        json={"request_id": payload["request_id"], "approved": True},
                    )
                    assert ack.status_code == 200
                    assert ack.json()["resolved"] is True
                elif ev["type"] == "turn_complete":
                    break

            worker.join(timeout=4.0)
            assert chat_holder["resp"].status_code == 200
            assert len(confirmed_requests) == 5
            assert clicks == [(-960.0, 270.0, "click")] * 5
            assert len(tool_results) == 1
            assert tool_results[0]["status"] == "max_steps_reached"
            assert len(tool_results[0]["steps"]) == 5


def test_12_clean_sidecar_lifespan_teardown(tmp_path: Path) -> None:
    """Behavior 12: FastAPI lifespan teardown stops voice pipeline, audio I/O, and SplashClient cleanly."""
    settings = _make_settings(tmp_path)
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT([])
    tts = _FakeTTS()

    app = create_app(
        settings,
        auth_token=_TEST_TOKEN,
        start_voice=True,
        audio_io=audio,
        stt=stt,
        tts=tts,
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.voice_pipeline is not None
        assert app.state.voice_pipeline.state == VoiceState.IDLE
        assert audio.capture_started is True
        assert app.state.client._client.is_closed() is False

    assert app.state.voice_pipeline.state == VoiceState.STOPPED
    assert audio.capture_started is False
    assert audio.stop_playback_calls >= 1
    assert tts.stop_calls >= 1
    assert app.state.client._client.is_closed() is True


@pytest.mark.live_splash
async def test_live_splash_health_and_chat_roundtrip(tmp_path: Path) -> None:
    """Optional live check against local Splash at http://127.0.0.1:8001/v1 (skips if stopped)."""
    settings = _make_settings(tmp_path)
    probe = SplashClient(settings)
    try:
        status = await probe.check_health()
    finally:
        await probe.aclose()

    if not status.online:
        pytest.skip("Local Splash server at http://127.0.0.1:8001/v1 is not running")

    app = create_app(settings, auth_token=_TEST_TOKEN, start_voice=False)
    with TestClient(app) as client:
        resp = client.get("/api/status", headers=_auth_headers())
        assert resp.status_code == 200
        body = resp.json()
        assert body["splash"]["online"] is True
        assert body["splash"]["vision"] is True

        chat = client.post(
            "/api/chat",
            headers=_auth_headers(),
            json={"message": "Reply with exactly: OK"},
        )
        assert chat.status_code == 200
        assert chat.json()["reply"]
