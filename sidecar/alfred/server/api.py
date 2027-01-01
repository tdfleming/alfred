"""FastAPI application factory, bearer-auth guards, REST routes, and WebSocket endpoint."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from alfred.brain.agent import Agent
from alfred.brain.client import SplashClient, ToolCallRequest
from alfred.brain.memory import CodingJobRecord, MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server.approval_routes import register_approval_routes
from alfred.server.settings_routes import SettingsService, register_settings_routes
from alfred.server.ws import EventBus
from alfred.tools.coding import CodingJobManager
from alfred.tools.mcp import (
    MCPManager,
    MCPSafetyMode,
    MCPServerConfig,
    parse_mcp_json_snippet,
    validate_server_name,
)
from alfred.tools.rex import RexClient, RexError
from alfred.tools.safety import (
    ConfirmRequest,
    ConfirmationManager,
    SafetyGuard,
    UnknownConfirmOption,
)
from alfred.tools.system import (
    PermissionStatus,
    check_macos_permissions,
    request_macos_permission,
)
from alfred.user_settings import SettingsStore
from alfred.voice.pipeline import VoicePipeline, VoiceState
from alfred.voice.tts import KOKORO_VOICE_CATALOG, _find_kokoro_assets

logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    """Request body for POST /api/chat."""

    message: str = Field(..., min_length=1)
    session_id: str | None = None
    input_source: Literal["text", "voice"] = "text"


_VOICE_ENABLED_KEY = "voice_enabled"


class ConfirmBody(BaseModel):
    """Request body for POST /api/confirm."""

    request_id: str = Field(..., min_length=1)
    approved: bool
    option_id: str | None = None


class EffortBody(BaseModel):
    """Request body for POST /api/config/effort."""

    mode: Literal["auto", "low", "high", "xhigh"]


class VoiceToggleBody(BaseModel):
    """Request body for POST /api/voice/toggle."""

    enabled: bool


class VoiceConfigBody(BaseModel):
    """Request body for POST /api/voice/config."""

    voice: str | None = None
    speed: float | None = Field(default=None, ge=0.75, le=1.4)


class VoicePreviewBody(BaseModel):
    """Request body for POST /api/voice/preview."""

    text: str = "At your service, sir. How may I help?"
    # Unsaved choices from the settings screen; the saved voice and speed are used otherwise.
    voice: str | None = Field(default=None, max_length=200)
    speed: float | None = Field(default=None, ge=0.75, le=1.4)


class PermissionRequestBody(BaseModel):
    """Request body for POST /api/permissions/request."""

    permission: Literal["microphone", "accessibility", "screen_recording"]


class WindowModeAckBody(BaseModel):
    """Request body for POST /api/window/mode-ack."""

    request_id: str = Field(..., min_length=1)


class MCPServerUpsertBody(BaseModel):
    """Request body for POST /api/mcp/servers (Paste JSON or Manual entry)."""

    raw_json: str | None = None
    name: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    safety: MCPSafetyMode = "smart"


class MCPServerUpdateBody(BaseModel):
    """Request body for POST /api/mcp/servers/{name}/update."""

    enabled: bool | None = None
    safety: MCPSafetyMode | None = None
    public_web: bool | None = None


def _verify_token(candidate: str | None, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _serialize_permissions(perms: PermissionStatus) -> dict[str, Any]:
    perm_dump: dict[str, Any] = perms.to_dict()
    perm_dump["all_granted"] = (
        perms.microphone and perms.accessibility and perms.screen_recording
    )
    perm_dump["instructions"] = perms.missing_instructions()
    return perm_dump


async def _iter_delta_queue(queue: asyncio.Queue[str | None]) -> AsyncIterator[str]:
    while True:
        item = await queue.get()
        if item is None:
            break
        yield item


def _cancel_task_threadsafe(task: asyncio.Task[Any]) -> None:
    if task.done():
        return
    try:
        task_loop = task.get_loop()
    except RuntimeError:
        return
    if task_loop.is_closed():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is task_loop:
        task.cancel()
        return
    try:
        task_loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        pass


def _signal_queue_end(queue: asyncio.Queue[str | None], loop: asyncio.AbstractEventLoop) -> None:
    if loop.is_closed():
        return
    try:
        if asyncio.get_running_loop() is loop:
            queue.put_nowait(None)
            return
    except RuntimeError:
        pass
    try:
        loop.call_soon_threadsafe(queue.put_nowait, None)
    except RuntimeError:
        pass


class _ServerRuntime:
    """Coordinates confirmations, active chat/voice turns, and emergency stop on the server."""

    def __init__(
        self,
        *,
        event_bus: EventBus,
        agent: Agent,
        confirm_mgr: ConfirmationManager,
        voice_pipeline: Any | None = None,
        coding_manager: CodingJobManager | None = None,
    ) -> None:
        self.event_bus = event_bus
        self.coding_manager = coding_manager
        self.agent = agent
        self.confirm_mgr = confirm_mgr
        self.voice_pipeline = voice_pipeline
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._active_confirm_id: str | None = None
        self._confirm_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_chat_tasks: set[asyncio.Task[Any]] = set()
        self._stopped_chat_tasks: set[asyncio.Task[Any]] = set()
        self._active_voice_turn: dict[str, Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.event_bus.bind_loop(loop)

    def _track_bg(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._bg_tasks.add(task)

        def _discard(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._bg_tasks.discard(done)

        task.add_done_callback(_discard)

    def register_chat_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._active_chat_tasks.add(task)

    def unregister_chat_task(self, task: asyncio.Task[Any]) -> bool:
        """Remove task and return True if emergency_stop cancelled it."""
        with self._lock:
            self._active_chat_tasks.discard(task)
            was_stopped = task in self._stopped_chat_tasks
            self._stopped_chat_tasks.discard(task)
            return was_stopped

    def is_sole_active_chat_task(self, task: asyncio.Task[Any]) -> bool:
        """Return True if task is the only currently registered active chat task."""
        with self._lock:
            return self._active_chat_tasks == {task}

    def has_active_turn(self) -> bool:
        """Return True if a text chat turn or voice turn is currently in progress."""
        with self._lock:
            voice_active = (
                self._active_voice_turn is not None
                and not self._active_voice_turn["done"]
            )
            return bool(self._active_chat_tasks) or voice_active

    def consume_stopped_flag(self, task: asyncio.Task[Any]) -> bool:
        with self._lock:
            if task in self._stopped_chat_tasks:
                self._stopped_chat_tasks.discard(task)
                return True
            return False

    def _pop_and_cancel_confirm_task(self, request_id: str) -> None:
        with self._lock:
            task = self._confirm_tasks.pop(request_id, None)
        if task is not None:
            _cancel_task_threadsafe(task)

    def _cancel_all_confirm_tasks(self) -> None:
        with self._lock:
            tasks = list(self._confirm_tasks.values())
            self._confirm_tasks.clear()
        for task in tasks:
            _cancel_task_threadsafe(task)

    def cancel_active_voice_turn(self) -> None:
        with self._lock:
            state = self._active_voice_turn
            if state is None or state["done"]:
                return
            if self._active_confirm_id is not None or state.get("confirm_active"):
                return
            state["interrupted"] = True
            queue = state["queue"]
            loop = state["loop"]
        self.agent.cancel()
        if queue is not None and loop is not None:
            _signal_queue_end(queue, loop)

    async def _enter_voice_confirm(self, request_id: str, speech: str, destructive: bool) -> None:
        current = asyncio.current_task()
        try:
            with self._lock:
                if self._active_confirm_id != request_id:
                    return
                pipeline = self.voice_pipeline
            if pipeline is None or not pipeline.enabled:
                return
            await pipeline.enter_confirmation(request_id, speech, destructive=destructive)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Voice confirmation prompt failed for %s", request_id)
        finally:
            with self._lock:
                if self._confirm_tasks.get(request_id) is current:
                    self._confirm_tasks.pop(request_id, None)

    async def on_confirm_request(self, req: ConfirmRequest) -> None:
        old_queue: asyncio.Queue[str | None] | None = None
        old_loop: asyncio.AbstractEventLoop | None = None
        with self._lock:
            self._active_confirm_id = req.request_id
            pipeline = self.voice_pipeline
            target_loop = self._loop
            if pipeline is not None and pipeline.enabled:
                active_turn = self._active_voice_turn
                if active_turn is not None and not active_turn["done"]:
                    active_turn["confirm_active"] = True
                    active_speak = active_turn["speak_task"]
                    if active_speak is not None:
                        active_turn["preempted_tasks"].add(active_speak)
                        active_turn["speak_task"] = None
                    old_queue = active_turn["queue"]
                    active_turn["queue"] = None
                    old_loop = active_turn["loop"]

        if old_queue is not None and old_loop is not None:
            _signal_queue_end(old_queue, old_loop)

        await self.event_bus.broadcast("confirm_request", req.model_dump())

        if pipeline is None or not pipeline.enabled:
            return

        note = f"{req.note} " if req.note else ""
        speech = (
            f"Confirm destructive action: {req.summary}. {note}Say yes confirm or no cancel."
            if req.destructive
            else f"Confirm {req.summary}. {note}Say allow or deny."
        )

        def _spawn() -> None:
            task = asyncio.create_task(
                self._enter_voice_confirm(req.request_id, speech, req.destructive)
            )
            should_cancel = False
            with self._lock:
                if self._active_confirm_id == req.request_id:
                    self._confirm_tasks[req.request_id] = task
                else:
                    should_cancel = True
            if should_cancel:
                task.cancel()
            else:
                self._track_bg(task)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if target_loop is not None and not target_loop.is_closed() and running_loop is not target_loop:
            target_loop.call_soon_threadsafe(_spawn)
        else:
            _spawn()

    async def on_confirm_resolved(self, request_id: str, approved: bool, source: str) -> None:
        with self._lock:
            if self._active_confirm_id == request_id:
                self._active_confirm_id = None
            active_turn = self._active_voice_turn
            if active_turn is not None:
                active_turn["confirm_active"] = self._active_confirm_id is not None
            pipeline = self.voice_pipeline

        self._pop_and_cancel_confirm_task(request_id)
        if pipeline is not None:
            try:
                pipeline.exit_confirmation()
            except Exception:
                logger.debug("Ignoring exit_confirmation error during resolution", exc_info=True)

        await self.event_bus.broadcast(
            "confirm_resolved",
            {"request_id": request_id, "approved": approved, "source": source},
        )

    async def handle_voice_utterance(self, text: str) -> None:
        pipeline = self.voice_pipeline
        if pipeline is None:
            return
        loop = asyncio.get_running_loop()
        session_id = self.agent.session_id

        turn_state: dict[str, Any] = {
            "done": False,
            "interrupted": False,
            "confirm_active": False,
            "preempted_tasks": set(),
            "queue": None,
            "speak_task": None,
            "loop": loop,
        }
        with self._lock:
            turn_state["confirm_active"] = self._active_confirm_id is not None
            self._active_voice_turn = turn_state

        def _ensure_speak_started() -> asyncio.Queue[str | None] | None:
            with self._lock:
                if (
                    turn_state["interrupted"]
                    or turn_state["done"]
                    or turn_state["confirm_active"]
                    or self._active_confirm_id is not None
                ):
                    return None
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
                if queue is not None:
                    return queue
                queue = asyncio.Queue()
                turn_state["queue"] = queue
                speak_task = asyncio.create_task(pipeline.speak_stream(_iter_delta_queue(queue)))
                turn_state["speak_task"] = speak_task

            def _cancel_agent_if_interrupted(done_task: asyncio.Task[None]) -> None:
                with self._lock:
                    if (
                        turn_state["done"]
                        or done_task in turn_state["preempted_tasks"]
                        or turn_state["confirm_active"]
                        or self._active_confirm_id is not None
                    ):
                        return
                    turn_state["interrupted"] = True
                self.agent.cancel()

            speak_task.add_done_callback(_cancel_agent_if_interrupted)
            return queue

        async def _on_delta(delta: str) -> None:
            await self.event_bus.broadcast(
                "token_delta", {"delta": delta, "session_id": self.agent.session_id or session_id}
            )
            with self._lock:
                interrupted = turn_state["interrupted"]
                confirm_active = bool(
                    turn_state["confirm_active"] or self._active_confirm_id is not None
                )
                speak_task: asyncio.Task[None] | None = turn_state["speak_task"]
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
            if interrupted:
                self.agent.cancel()
                return
            if confirm_active:
                return
            if speak_task is not None and speak_task.done():
                with self._lock:
                    if (
                        speak_task in turn_state["preempted_tasks"]
                        or turn_state["confirm_active"]
                        or self._active_confirm_id is not None
                    ):
                        return
                    turn_state["interrupted"] = True
                self.agent.cancel()
                return
            if queue is None:
                if not delta.strip():
                    return
                queue = _ensure_speak_started()
                if queue is None:
                    with self._lock:
                        still_confirming = bool(
                            turn_state["confirm_active"] or self._active_confirm_id is not None
                        )
                    if not still_confirming:
                        self.agent.cancel()
                    return
            queue.put_nowait(delta)

        async def _on_tool_call(tc: ToolCallRequest) -> None:
            await self.event_bus.broadcast(
                "tool_call",
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments_json": tc.arguments_json,
                    "session_id": self.agent.session_id or session_id,
                },
            )

        reply = ""
        try:
            reply = await self.agent.run_turn(
                text,
                input_source="voice",
                on_delta=_on_delta,
                on_tool_call=_on_tool_call,
            )
        finally:
            with self._lock:
                turn_state["done"] = True
                interrupted = bool(turn_state["interrupted"])
                if self._active_voice_turn is turn_state:
                    self._active_voice_turn = None
                queue = turn_state["queue"]
                speak_task = turn_state["speak_task"]
                preempted_tasks = list(turn_state["preempted_tasks"])
                turn_state["preempted_tasks"].clear()
            if queue is not None:
                queue.put_nowait(None)
            tasks_to_wait = [t for t in (*preempted_tasks, speak_task) if t is not None]
            if tasks_to_wait:
                await asyncio.gather(*tasks_to_wait, return_exceptions=True)
            await self.event_bus.broadcast(
                "turn_complete",
                {
                    "reply": reply,
                    "session_id": self.agent.session_id or session_id,
                    "cancelled": interrupted,
                },
            )

    async def handle_voice_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if (
            event_type == "state_changed"
            and payload.get("previous") == "thinking"
            and payload.get("state") in {"listening", "stopped"}
        ):
            self.cancel_active_voice_turn()
        if event_type == "audio_level":
            with self._lock:
                pipeline = self.voice_pipeline
            if pipeline is not None and pipeline.state == VoiceState.STOPPED:
                return
            if payload.get("state") == VoiceState.STOPPED.value:
                return
        await self.event_bus.broadcast(event_type, payload)

    async def emergency_stop(self, *, emit_event: bool = True) -> int:
        self.agent.cancel()
        cancelled_confirms = self.confirm_mgr.cancel_all()

        with self._lock:
            self._active_confirm_id = None
            if self._active_voice_turn is not None:
                self._active_voice_turn["confirm_active"] = False
            chat_tasks = list(self._active_chat_tasks)
            self._stopped_chat_tasks.update(chat_tasks)
            pipeline = self.voice_pipeline

        self.cancel_active_voice_turn()
        self._cancel_all_confirm_tasks()
        for task in chat_tasks:
            _cancel_task_threadsafe(task)

        if pipeline is not None:
            try:
                pipeline.interrupt(VoiceState.STOPPED)
            except Exception:
                logger.debug("Ignoring voice interrupt error during emergency stop", exc_info=True)

        if emit_event:
            await self.event_bus.broadcast("state_changed", {"state": "stopped"})

        if self.coding_manager is not None:
            try:
                await self.coding_manager.cancel_all()
            except Exception:
                logger.exception("Failed to cancel coding jobs during emergency stop")
        return cancelled_confirms


def _build_server_voice_pipeline(
    settings: Settings,
    runtime: _ServerRuntime,
    *,
    audio_io: Any | None = None,
    stt: Any | None = None,
    tts: Any | None = None,
) -> VoicePipeline:
    from alfred.voice.audio_io import create_audio_io
    from alfred.voice.stt import LocalSTT
    from alfred.voice.tts import LocalTTS

    resolved_audio = audio_io if audio_io is not None else create_audio_io()
    resolved_stt = stt if stt is not None else LocalSTT(settings.voice.stt_model)
    resolved_tts = (
        tts
        if tts is not None
        else LocalTTS(
            voice=settings.voice.tts_voice,
            fallback_voice=settings.voice.tts_fallback_voice,
            speed=settings.voice.tts_speed,
            model_dir=settings.kokoro_model_dir,
        )
    )

    def _on_confirm_decision(request_id: str, approved: bool, source: str) -> None:
        runtime.confirm_mgr.resolve(request_id, approved, source)

    return VoicePipeline(
        settings,
        resolved_audio,
        stt=resolved_stt,
        tts=resolved_tts,
        on_utterance=runtime.handle_voice_utterance,
        on_confirm_decision=_on_confirm_decision,
        on_event=runtime.handle_voice_event,
        on_interrupt=runtime.cancel_active_voice_turn,
    )


def create_app(
    settings: Settings,
    auth_token: str,
    start_voice: bool = True,
    *,
    resume: bool = False,
    client: SplashClient | None = None,
    memory: MemoryStore | None = None,
    agent: Agent | None = None,
    voice_pipeline: Any | None = None,
    confirm_mgr: ConfirmationManager | None = None,
    event_bus: EventBus | None = None,
    mcp_manager: MCPManager | None = None,
    rex_client: RexClient | None = None,
    coding_manager: CodingJobManager | None = None,
    audio_io: Any | None = None,
    stt: Any | None = None,
    tts: Any | None = None,
    capture_ack_timeout: float = 2.0,
) -> FastAPI:
    """Create the loopback bearer-authenticated FastAPI application for Alfred."""
    if not auth_token or not auth_token.strip():
        raise ValueError("auth_token must be a non-empty string")

    settings_store = SettingsStore(settings)
    bus = event_bus or EventBus(capture_ack_timeout=capture_ack_timeout)
    resolved_memory = memory or MemoryStore(settings.db_path)
    owns_client = client is None
    resolved_client = client or SplashClient(settings)
    resolved_confirm = confirm_mgr or ConfirmationManager(
        timeout_seconds=float(settings.safety.confirm_timeout_seconds)
    )
    guard = SafetyGuard(settings)
    resolved_rex = rex_client or RexClient(settings, guard)
    resolved_coding = coding_manager or CodingJobManager(
        settings, resolved_memory, guard, resolved_rex
    )

    registry, resolved_confirm = build_tool_registry(
        settings,
        resolved_memory,
        client=resolved_client,  # type: ignore[arg-type]
        confirm_mgr=resolved_confirm,
        visibility_hook=bus,
        rex_client=resolved_rex,
        coding_manager=resolved_coding,
    )
    resolved_mcp = mcp_manager or MCPManager(
        settings.mcp_config_path, safety_guard=registry.safety_guard
    )
    resolved_agent = agent or Agent(
        client=resolved_client,
        memory=resolved_memory,
        settings=settings,
        registry=registry,
    )
    if resolved_agent.session_id is None:
        latest_session_id = resolved_memory.get_latest_session_id()
        if latest_session_id is not None:
            resolved_agent.session_id = latest_session_id

    runtime = _ServerRuntime(
        event_bus=bus,
        agent=resolved_agent,  # type: ignore[arg-type]
        confirm_mgr=resolved_confirm,
        voice_pipeline=voice_pipeline,
        coding_manager=resolved_coding,
    )

    settings_service = SettingsService(
        settings_store,
        agent=resolved_agent,  # type: ignore[arg-type]
        client=resolved_client,
        confirm_mgr=resolved_confirm,
        guards=(guard, registry.safety_guard),
        event_bus=bus,
        get_voice_pipeline=lambda: runtime.voice_pipeline,
        has_active_turn=runtime.has_active_turn,
    )

    if resolved_confirm.on_request is None:
        resolved_confirm.on_request = runtime.on_confirm_request
    if resolved_confirm.on_resolved is None:
        resolved_confirm.on_resolved = runtime.on_confirm_resolved

    async def _on_coding_job_updated(job: CodingJobRecord, announce: bool) -> None:
        await bus.broadcast(
            "coding_job_updated",
            {
                "job": job.model_dump(),
                "active_project": resolved_memory.get_kv("active_project"),
            },
        )
        if not announce or job.status not in {"completed", "failed", "cancelled", "timed_out"}:
            return
        pipeline = runtime.voice_pipeline
        if (
            pipeline is None
            or not getattr(pipeline, "enabled", False)
            or getattr(pipeline, "state", None) != VoiceState.IDLE
            or runtime.has_active_turn()
        ):
            return
        project_name = Path(job.project_path).name or "project"
        if job.status == "completed":
            line = f"{job.agent} finished your {job.mode} task in {project_name}."
        elif job.status == "timed_out":
            line = f"{job.agent} timed out on your task in {project_name}."
        elif job.status == "cancelled":
            line = f"{job.agent} task in {project_name} was cancelled."
        else:
            line = f"{job.agent} hit an error in {project_name}."
        if hasattr(pipeline, "speak_stream"):
            task = asyncio.create_task(pipeline.speak_stream([line]))
            runtime._track_bg(task)

    if resolved_coding.on_job_updated is None:
        resolved_coding.on_job_updated = _on_coding_job_updated

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        runtime.bind_loop(loop)

        try:
            await resolved_coding.start()
        except Exception:
            logger.exception("Failed to initialize coding job manager")

        try:
            await resolved_mcp.start(registry)
        except Exception:
            logger.exception("Failed to initialize MCP manager")

        if start_voice and runtime.voice_pipeline is None:
            try:
                runtime.voice_pipeline = _build_server_voice_pipeline(
                    settings,
                    runtime,
                    audio_io=audio_io,
                    stt=stt,
                    tts=tts,
                )
                app.state.voice_pipeline = runtime.voice_pipeline
            except Exception as exc:
                logger.exception("Failed to initialize voice pipeline")
                await bus.broadcast("error", {"source": "voice_init", "message": str(exc)})

        if start_voice and runtime.voice_pipeline is not None:
            try:
                if resume and resolved_memory.get_kv(_VOICE_ENABLED_KEY) == "false":
                    # The user turned the microphone off before the last server stopped.
                    runtime.voice_pipeline.set_enabled(False)
                else:
                    resolved_memory.set_kv(_VOICE_ENABLED_KEY, "true")
                    await runtime.voice_pipeline.start()
            except Exception as exc:
                logger.exception("Failed to start voice pipeline")
                await bus.broadcast("error", {"source": "voice_start", "message": str(exc)})

        try:
            yield
        finally:
            await runtime.emergency_stop(emit_event=False)
            try:
                await resolved_coding.aclose()
            except Exception:
                logger.debug("Ignoring coding_manager.aclose error on shutdown", exc_info=True)
            try:
                await resolved_mcp.aclose()
            except Exception:
                logger.debug("Ignoring mcp_manager.aclose error on shutdown", exc_info=True)
            if runtime.voice_pipeline is not None:
                try:
                    await runtime.voice_pipeline.stop()
                except Exception:
                    logger.debug("Ignoring voice_pipeline.stop error on shutdown", exc_info=True)
            if owns_client and hasattr(resolved_client, "aclose"):
                try:
                    await resolved_client.aclose()
                except Exception:
                    logger.debug("Ignoring SplashClient.aclose error on shutdown", exc_info=True)

    app = FastAPI(title="Alfred Sidecar", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:1420",
            "http://127.0.0.1:1420",
            "tauri://localhost",
            "http://tauri.localhost",
            "https://tauri.localhost",
        ],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.state.event_bus = bus
    app.state.memory = resolved_memory
    app.state.client = resolved_client
    app.state.agent = resolved_agent
    app.state.confirm_mgr = resolved_confirm
    app.state.voice_pipeline = runtime.voice_pipeline
    app.state.runtime = runtime
    app.state.mcp_manager = resolved_mcp
    app.state.rex_client = resolved_rex
    app.state.coding_manager = resolved_coding

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if not authorization:
            raise HTTPException(status_code=401, detail="Missing bearer token")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not _verify_token(token.strip(), auth_token):
            raise HTTPException(status_code=401, detail="Invalid bearer token")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status", dependencies=[Depends(require_auth)])
    async def get_status() -> dict[str, Any]:
        splash_status = await resolved_client.check_health()
        splash_dump = splash_status.model_dump()
        await bus.broadcast("splash_status", splash_dump)

        perms = check_macos_permissions()
        perm_dump = _serialize_permissions(perms)

        pipeline = runtime.voice_pipeline
        voice_state = pipeline.state.value if pipeline is not None else VoiceState.STOPPED.value
        voice_enabled = bool(pipeline.enabled) if pipeline is not None else False
        aec_active = (
            bool(pipeline.audio_io.aec_active)
            if pipeline is not None and getattr(pipeline, "audio_io", None) is not None
            else False
        )
        tts_obj = getattr(pipeline, "tts", None) if pipeline is not None else None
        tts_voice = str(getattr(tts_obj, "voice", settings.voice.tts_voice))
        tts_speed = float(getattr(tts_obj, "speed", settings.voice.tts_speed))
        if tts_obj is not None and hasattr(tts_obj, "engine"):
            tts_engine = str(tts_obj.engine)
        else:
            tts_engine = "kokoro" if _find_kokoro_assets(settings.kokoro_model_dir) is not None else "say"
        if tts_obj is not None and hasattr(tts_obj, "available_voices"):
            available_voices = tts_obj.available_voices()
        else:
            available_voices = [dict(entry) for entry in KOKORO_VOICE_CATALOG]
        return {
            "splash": splash_dump,
            "permissions": perm_dump,
            "effort_mode": resolved_agent.effort_mode,
            "voice_state": voice_state,
            "voice_enabled": voice_enabled,
            "aec_active": aec_active,
            "tts_voice": tts_voice,
            "tts_speed": tts_speed,
            "tts_engine": tts_engine,
            "available_voices": available_voices,
        }

    @app.post("/api/chat", dependencies=[Depends(require_auth)])
    async def post_chat(body: ChatRequest) -> dict[str, Any]:
        message = body.message.strip()
        if not message:
            raise HTTPException(status_code=422, detail="message must not be empty")

        session_id = body.session_id or resolved_agent.session_id
        if session_id is None:
            session_id = resolved_memory.create_session()
        resolved_agent.session_id = session_id

        async def _on_delta(delta: str) -> None:
            await bus.broadcast("token_delta", {"delta": delta, "session_id": session_id})

        async def _on_draft_discarded() -> None:
            await bus.broadcast("draft_discarded", {"session_id": session_id})

        async def _on_tool_call(tc: ToolCallRequest) -> None:
            await bus.broadcast(
                "tool_call",
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments_json": tc.arguments_json,
                    "session_id": session_id,
                },
            )

        chat_task = asyncio.create_task(
            resolved_agent.run_turn(
                message,
                input_source=body.input_source,
                session_id=session_id,
                on_delta=_on_delta,
                on_tool_call=_on_tool_call,
                on_draft_discarded=_on_draft_discarded,
            )
        )
        runtime.register_chat_task(chat_task)
        cancelled = False
        reply = ""
        try:
            reply = await chat_task
            cancelled = runtime.consume_stopped_flag(chat_task)
        except asyncio.CancelledError:
            stopped = runtime.consume_stopped_flag(chat_task)
            if stopped:
                cancelled = True
            else:
                if runtime.is_sole_active_chat_task(chat_task):
                    resolved_agent.cancel()
                if not chat_task.done():
                    chat_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await chat_task
                raise
        except Exception as exc:
            await bus.broadcast("error", {"source": "chat", "message": str(exc)})
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        finally:
            if not chat_task.done():
                if runtime.is_sole_active_chat_task(chat_task):
                    resolved_agent.cancel()
                chat_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await chat_task
            runtime.unregister_chat_task(chat_task)

        await bus.broadcast(
            "turn_complete",
            {"reply": reply, "session_id": session_id, "cancelled": cancelled},
        )
        return {"reply": reply, "session_id": session_id, "cancelled": cancelled}

    @app.post("/api/confirm", dependencies=[Depends(require_auth)])
    async def post_confirm(body: ConfirmBody) -> dict[str, Any]:
        try:
            resolved = resolved_confirm.resolve(
                body.request_id, body.approved, "ui_click", body.option_id
            )
        except UnknownConfirmOption as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "request_id": body.request_id,
            "approved": body.approved,
            "resolved": resolved,
        }

    @app.post("/api/stop", dependencies=[Depends(require_auth)])
    async def post_stop() -> dict[str, Any]:
        cancelled_count = await runtime.emergency_stop(emit_event=True)
        return {"state": "stopped", "cancelled_confirmations": cancelled_count}

    @app.post("/api/config/effort", dependencies=[Depends(require_auth)])
    async def post_effort(body: EffortBody) -> dict[str, str]:
        await settings_service.update({"effort_mode": body.mode})
        return {"effort_mode": resolved_agent.effort_mode}

    register_settings_routes(app, settings_service, require_auth)
    register_approval_routes(app, registry, require_auth)

    @app.post("/api/voice/toggle", dependencies=[Depends(require_auth)])
    async def post_voice_toggle(body: VoiceToggleBody) -> dict[str, Any]:
        pipeline = runtime.voice_pipeline
        if pipeline is None:
            if body.enabled:
                raise HTTPException(status_code=503, detail="Voice pipeline is not available.")
            return {"enabled": False, "voice_state": VoiceState.STOPPED.value}

        if body.enabled and not getattr(pipeline, "_started", True):
            await pipeline.start()
        else:
            pipeline.set_enabled(body.enabled)
        resolved_memory.set_kv(_VOICE_ENABLED_KEY, "true" if body.enabled else "false")
        return {"enabled": bool(pipeline.enabled), "voice_state": pipeline.state.value}

    @app.post("/api/voice/listen", dependencies=[Depends(require_auth)])
    async def post_voice_listen() -> dict[str, str]:
        pipeline = runtime.voice_pipeline
        if pipeline is None or not pipeline.enabled:
            raise HTTPException(status_code=503, detail="Voice pipeline is not active.")
        pipeline.trigger_listen()
        return {"state": pipeline.state.value}

    @app.post("/api/voice/config", dependencies=[Depends(require_auth)])
    async def post_voice_config(body: VoiceConfigBody) -> dict[str, Any]:
        next_voice = settings.voice.tts_voice
        if body.voice is not None:
            cleaned = body.voice.strip()
            if not cleaned:
                raise HTTPException(status_code=422, detail="voice must not be empty")
            next_voice = cleaned
        next_speed = settings.voice.tts_speed if body.speed is None else float(body.speed)

        await settings_service.update(
            {"voice.tts_voice": next_voice, "voice.tts_speed": next_speed}
        )

        pipeline = runtime.voice_pipeline
        tts_obj = getattr(pipeline, "tts", None) if pipeline is not None else None
        if tts_obj is not None and hasattr(tts_obj, "engine"):
            tts_engine = str(tts_obj.engine)
        else:
            tts_engine = "kokoro" if _find_kokoro_assets(settings.kokoro_model_dir) is not None else "say"
        return {
            "tts_voice": next_voice,
            "tts_speed": next_speed,
            "tts_engine": tts_engine,
        }

    @app.post("/api/voice/preview", dependencies=[Depends(require_auth)])
    async def post_voice_preview(body: VoicePreviewBody = VoicePreviewBody()) -> dict[str, Any]:
        pipeline = runtime.voice_pipeline
        tts_obj = getattr(pipeline, "tts", None) if pipeline is not None else None
        audio_obj = getattr(pipeline, "audio_io", None) if pipeline is not None else None
        if pipeline is None or tts_obj is None or audio_obj is None:
            raise HTTPException(status_code=503, detail="Voice pipeline is not available.")

        sample_text = body.text.strip() or VoicePreviewBody().text
        sample_voice = body.model_dump(include={"voice", "speed"}, exclude_none=True)
        pcm, sample_rate = await asyncio.to_thread(
            tts_obj.synthesize, sample_text, **sample_voice
        )
        if getattr(pcm, "size", 0) > 0:
            audio_obj.play_pcm(pcm, sample_rate)
        tts_engine = str(getattr(tts_obj, "engine", "say"))
        return {
            "ok": True,
            "tts_voice": body.voice or str(getattr(tts_obj, "voice", settings.voice.tts_voice)),
            "tts_engine": tts_engine,
        }

    @app.post("/api/window/capture-ack", dependencies=[Depends(require_auth)])
    async def post_capture_ack() -> dict[str, bool]:
        acked = bus.ack_capture()
        return {"acked": acked}

    @app.post("/api/window/mode-ack", dependencies=[Depends(require_auth)])
    async def post_window_mode_ack(body: WindowModeAckBody) -> dict[str, bool]:
        acked = bus.ack_window_mode(body.request_id)
        return {"acked": acked}

    @app.post("/api/permissions/request", dependencies=[Depends(require_auth)])
    async def post_request_permission(body: PermissionRequestBody) -> dict[str, Any]:
        status = await asyncio.to_thread(request_macos_permission, body.permission)
        return {"permissions": _serialize_permissions(status)}

    @app.get("/api/sessions", dependencies=[Depends(require_auth)])
    async def get_sessions(
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return {
            "sessions": [s.model_dump() for s in resolved_memory.list_sessions(limit=limit)],
            "active_session_id": resolved_agent.session_id,
        }

    @app.post("/api/sessions/new", dependencies=[Depends(require_auth)])
    async def post_new_session() -> dict[str, Any]:
        if runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot switch sessions while a turn is in progress",
            )
        resolved_agent.session_id = None
        await bus.broadcast("session_changed", {"session_id": None})
        return {"session_id": None}

    @app.get("/api/sessions/{session_id}/messages", dependencies=[Depends(require_auth)])
    async def get_session_messages(
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        if resolved_memory.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        return {
            "session_id": session_id,
            "messages": resolved_memory.get_messages(session_id, limit=limit),
        }

    @app.post("/api/sessions/{session_id}/select", dependencies=[Depends(require_auth)])
    async def post_select_session(
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        if runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot switch sessions while a turn is in progress",
            )
        if resolved_memory.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        resolved_agent.session_id = session_id
        await bus.broadcast("session_changed", {"session_id": session_id})
        return {
            "session_id": session_id,
            "messages": resolved_memory.get_messages(session_id, limit=limit),
        }

    @app.delete("/api/sessions/{session_id}", dependencies=[Depends(require_auth)])
    async def delete_session(session_id: str) -> dict[str, Any]:
        if session_id == resolved_agent.session_id and runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot delete the active session while a turn is in progress",
            )
        deleted = resolved_memory.delete_session(session_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        if resolved_agent.session_id == session_id:
            resolved_agent.session_id = None
            await bus.broadcast("session_changed", {"session_id": None})
        return {
            "deleted": True,
            "id": session_id,
            "active_session_id": resolved_agent.session_id,
        }

    @app.get("/api/mcp/servers", dependencies=[Depends(require_auth)])
    async def get_mcp_servers() -> dict[str, Any]:
        return {"servers": [s.model_dump() for s in resolved_mcp.list_statuses()]}

    @app.post("/api/mcp/servers", dependencies=[Depends(require_auth)])
    async def post_mcp_servers(body: MCPServerUpsertBody) -> dict[str, Any]:
        try:
            if body.raw_json is not None and body.raw_json.strip():
                parsed = parse_mcp_json_snippet(body.raw_json, default_safety=body.safety)
            else:
                if not body.name or not body.command:
                    raise ValueError(
                        "Provide either raw_json or both 'name' and 'command'."
                    )
                server_name = validate_server_name(body.name)
                parsed = {
                    server_name: MCPServerConfig(
                        command=body.command,
                        args=body.args,
                        env=body.env,
                        enabled=body.enabled,
                        safety=body.safety,
                    )
                }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        statuses = await resolved_mcp.upsert_servers(parsed)
        return {
            "servers": [s.model_dump() for s in statuses],
            "added": list(parsed.keys()),
        }

    @app.post("/api/mcp/servers/{name}/reload", dependencies=[Depends(require_auth)])
    async def post_reload_mcp_server(name: str) -> dict[str, Any]:
        try:
            status = await resolved_mcp.reload_server(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found") from exc
        return {"server": status.model_dump()}

    @app.post("/api/mcp/servers/{name}/update", dependencies=[Depends(require_auth)])
    async def post_update_mcp_server(name: str, body: MCPServerUpdateBody) -> dict[str, Any]:
        try:
            status = await resolved_mcp.update_server(
                name, enabled=body.enabled, safety=body.safety, public_web=body.public_web
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found") from exc
        return {"server": status.model_dump()}

    @app.delete("/api/mcp/servers/{name}", dependencies=[Depends(require_auth)])
    async def delete_mcp_server(name: str) -> dict[str, Any]:
        removed = await resolved_mcp.remove_server(name)
        if not removed:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found")
        return {"deleted": True, "name": name}

    @app.get("/api/coding/jobs", dependencies=[Depends(require_auth)])
    async def get_coding_jobs(
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        jobs = resolved_memory.list_coding_jobs(limit=limit)
        return {
            "jobs": [job.model_dump() for job in jobs],
            "active_project": resolved_memory.get_kv("active_project"),
        }

    @app.post("/api/coding/jobs/{job_id}/cancel", dependencies=[Depends(require_auth)])
    async def post_cancel_coding_job(job_id: str) -> dict[str, Any]:
        job = await resolved_coding.cancel_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Coding job '{job_id}' not found")
        return {"job": job.model_dump()}

    @app.post("/api/coding/jobs/{job_id}/open", dependencies=[Depends(require_auth)])
    async def post_open_coding_job(job_id: str) -> dict[str, Any]:
        try:
            opened = await resolved_coding.open_in_rex(job_id=job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Coding job '{job_id}' not found") from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RexError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        updated = resolved_memory.get_coding_job(job_id)
        return {
            **opened,
            "job": updated.model_dump() if updated is not None else None,
        }

    @app.get("/api/memory", dependencies=[Depends(require_auth)])
    async def get_memory() -> dict[str, list[dict[str, Any]]]:
        return {"memories": [fact.model_dump() for fact in resolved_memory.list_memories()]}

    @app.delete("/api/memory/{fact_id}", dependencies=[Depends(require_auth)])
    async def delete_memory(fact_id: int) -> dict[str, Any]:
        deleted = resolved_memory.delete_memory(fact_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Memory {fact_id} not found")
        return {"deleted": True, "id": fact_id}

    @app.get("/api/logs", dependencies=[Depends(require_auth)])
    async def get_logs(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, list[dict[str, Any]]]:
        return {"logs": [entry.model_dump() for entry in resolved_memory.list_actions(limit=limit)]}

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket, token: str | None = Query(default=None)) -> None:
        if not _verify_token(token, auth_token):
            await ws.close(code=1008)
            return
        await bus.connect(ws)
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            bus.disconnect(ws)

    return app
