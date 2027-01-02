"""FastAPI application factory, bearer-auth guards, REST routes, and WebSocket endpoint."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, StringConstraints

from alfred.brain.agent import Agent
from alfred.brain.client import LLMClient, ToolCallRequest
from alfred.brain.memory import CodingJobRecord, MemoryStore, loaded_memories
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server.approval_routes import register_approval_routes
from alfred.server.coding_routes import register_coding_routes
from alfred.server.folder_routes import register_folder_routes
from alfred.server.mcp_routes import register_mcp_routes
from alfred.server.runtime import ServerRuntime, build_server_voice_pipeline
from alfred.server.session_routes import register_session_routes
from alfred.server.service_routes import register_service_routes
from alfred.server.settings_routes import SettingsService, register_settings_routes
from alfred.server.skill_routes import register_skill_routes
from alfred.server.website_routes import register_website_routes
from alfred.server.voice_routes import VOICE_ENABLED_KEY, register_voice_routes
from alfred.server.ws import EventBus
from alfred.tools.outgoing import InvalidEdit
from alfred.tools.coding import CodingJobManager
from alfred.tools.memory_tools import MAX_MEMORY_CHARS
from alfred.tools.skills import SkillStore
from alfred.tools.mcp import MCPManager
from alfred.tools.rex import RexClient
from alfred.tools.safety import ConfirmationManager, SafetyGuard, UnknownConfirmOption
from alfred.tools.system import PermissionStatus, check_macos_permissions, request_macos_permission
from alfred.user_settings import SettingsStore
from alfred.voice.pipeline import VoiceState
from alfred.voice.tts import KOKORO_VOICE_CATALOG, _find_kokoro_assets

logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    """Request body for POST /api/chat."""

    message: str = Field(..., min_length=1)
    session_id: str | None = None
    input_source: Literal["text", "voice"] = "text"


class ConfirmBody(BaseModel):
    """Request body for POST /api/confirm."""

    request_id: str = Field(..., min_length=1)
    approved: bool
    option_id: str | None = None
    # Changes to a message, by field.
    edits: dict[str, Annotated[str, Field(max_length=1_000_000)]] | None = None


class EffortBody(BaseModel):
    """Request body for POST /api/config/effort."""

    mode: Literal["auto", "low", "high", "xhigh"]


class PermissionRequestBody(BaseModel):
    """Request body for POST /api/permissions/request."""

    permission: Literal["microphone", "accessibility", "screen_recording"]


class MemoryPatchBody(BaseModel):
    """Request body for PATCH /api/memory/{id}; anything left out stays as it is."""

    content: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MEMORY_CHARS),
    ] | None = None
    private: bool | None = None
    pinned: bool | None = None


class WindowModeAckBody(BaseModel):
    """Request body for POST /api/window/mode-ack."""

    request_id: str = Field(..., min_length=1)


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


def create_app(
    settings: Settings,
    auth_token: str,
    start_voice: bool = True,
    *,
    resume: bool = False,
    client: LLMClient | None = None,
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
    resolved_client = client or LLMClient(settings)
    resolved_confirm = confirm_mgr or ConfirmationManager(
        timeout_seconds=float(settings.safety.confirm_timeout_seconds)
    )
    guard = SafetyGuard(settings)
    resolved_rex = rex_client or RexClient(settings, guard)
    resolved_coding = coding_manager or CodingJobManager(
        settings, resolved_memory, guard, resolved_rex, can_ask=True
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
    if registry.services is not None:
        registry.services.servers = resolved_mcp.servers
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

    runtime = ServerRuntime(
        event_bus=bus,
        agent=resolved_agent,  # type: ignore[arg-type]
        confirm_mgr=resolved_confirm,
        voice_pipeline=voice_pipeline,
        coding_manager=resolved_coding,
        websites=registry.websites,
    )
    if registry.websites is not None:
        registry.websites.on_change = partial(bus.broadcast, "website_changed")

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
        waiting = job.request is not None
        if not announce or not waiting and job.status not in {"completed", "failed", "cancelled", "timed_out"}:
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
        if job.request is not None:
            needs = "has a question" if job.request["kind"] == "question" else "needs your permission"
            line = f"{job.agent} {needs} in {project_name}. Please answer it in the Jobs window."
        elif job.status == "completed":
            line = f"{job.agent} finished your {job.mode} task in {project_name}."
            if job.work_copy is not None:
                failed = job.tests is not None and not job.tests["passed"]
                line += " Your tests failed." if failed else " It's ready to review."
        elif job.status == "timed_out":
            line = f"{job.agent} timed out on your task in {project_name}."
        elif job.status == "cancelled":
            line = f"{job.agent} task in {project_name} was cancelled."
        else:
            line = f"{job.agent} hit an error in {project_name}."
        if hasattr(pipeline, "speak_stream"):
            task = asyncio.create_task(pipeline.speak_stream([line]))
            runtime.track_bg(task)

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
                runtime.voice_pipeline = build_server_voice_pipeline(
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
                if resume and resolved_memory.get_kv(VOICE_ENABLED_KEY) == "false":
                    # The user turned the microphone off before the last server stopped.
                    runtime.voice_pipeline.set_enabled(False)
                else:
                    resolved_memory.set_kv(VOICE_ENABLED_KEY, "true")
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
                    logger.debug("Ignoring LLMClient.aclose error on shutdown", exc_info=True)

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
        llm_status = await resolved_client.check_health()
        llm_dump = llm_status.model_dump()
        await bus.broadcast("llm_status", llm_dump)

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
            "llm": llm_dump,
            "permissions": perm_dump,
            "effort_mode": resolved_agent.effort_mode,
            "voice_state": voice_state,
            "voice_enabled": voice_enabled,
            "aec_active": aec_active,
            "tts_voice": tts_voice,
            "tts_speed": tts_speed,
            "tts_engine": tts_engine,
            "speech_detection": getattr(pipeline, "speech_detection", None),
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
                    "summary": resolved_agent.describe_call(tc),
                    "session_id": session_id,
                },
            )

        async def _on_step(step: dict[str, Any]) -> None:
            await bus.broadcast("tool_result", {"step": step, "session_id": session_id})

        async def _on_new_chat(new_id: str | None, request: str) -> None:
            nonlocal session_id
            session_id = new_id
            await bus.broadcast("new_chat", {"session_id": new_id, "request": request})

        chat_task = asyncio.create_task(
            resolved_agent.run_turn(
                message,
                input_source=body.input_source,
                session_id=session_id,
                on_delta=_on_delta,
                on_tool_call=_on_tool_call,
                on_draft_discarded=_on_draft_discarded,
                on_step=_on_step,
                on_new_chat=_on_new_chat,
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
            {
                "reply": reply,
                "session_id": session_id,
                "cancelled": cancelled,
                "sources": resolved_agent.memory.get_last_sources(session_id),
            },
        )
        return {"reply": reply, "session_id": session_id, "cancelled": cancelled}

    @app.post("/api/confirm", dependencies=[Depends(require_auth)])
    async def post_confirm(body: ConfirmBody) -> dict[str, Any]:
        try:
            resolved = resolved_confirm.resolve(
                body.request_id, body.approved, "ui_click", body.option_id, body.edits
            )
        except (UnknownConfirmOption, InvalidEdit) as exc:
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
    register_skill_routes(app, SkillStore(settings, resolved_memory), require_auth)
    register_folder_routes(app, settings_service, registry.safety_guard, require_auth)
    if registry.services is not None:
        register_service_routes(app, registry.services, require_auth)
    if registry.websites is not None:
        register_website_routes(app, registry.websites, require_auth)
    register_voice_routes(app, runtime, settings_service, resolved_memory, require_auth)
    register_session_routes(app, runtime, resolved_memory, registry.safety_guard, require_auth)
    register_mcp_routes(app, resolved_mcp, require_auth)
    register_coding_routes(app, resolved_coding, resolved_memory, require_auth)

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

    @app.get("/api/memory", dependencies=[Depends(require_auth)])
    async def get_memory() -> dict[str, list[dict[str, Any]]]:
        facts = resolved_memory.list_memories()
        loaded = {fact.id for fact in loaded_memories(facts)}
        return {"memories": [{**fact.model_dump(), "loaded": fact.id in loaded} for fact in facts]}

    @app.patch("/api/memory/{fact_id}", dependencies=[Depends(require_auth)])
    async def patch_memory(fact_id: int, body: MemoryPatchBody) -> dict[str, Any]:
        fact = resolved_memory.update_memory(
            fact_id, content=body.content, private=body.private, pinned=body.pinned
        )
        if fact is None:
            raise HTTPException(status_code=404, detail=f"Memory {fact_id} not found")
        return {"memory": fact.model_dump()}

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
