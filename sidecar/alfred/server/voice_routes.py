"""Voice REST routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from alfred.brain.memory import MemoryStore
from alfred.server.runtime import ServerRuntime
from alfred.server.settings_routes import SettingsService
from alfred.voice.pipeline import VoiceState
from alfred.voice.tts import _find_kokoro_assets


# Remembers a turned-off microphone, for a server that replaces this one.
VOICE_ENABLED_KEY = "voice_enabled"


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


def register_voice_routes(
    app: FastAPI,
    runtime: ServerRuntime,
    settings_service: SettingsService,
    memory: MemoryStore,
    require_auth: Callable[..., None],
) -> None:
    """Add the /api/voice routes."""
    settings = settings_service.settings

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
        memory.set_kv(VOICE_ENABLED_KEY, "true" if body.enabled else "false")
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
