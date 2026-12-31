"""Settings REST routes, and applying saved changes to running components."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from alfred.brain.agent import Agent
from alfred.brain.client import SplashClient
from alfred.server.ws import EventBus
from alfred.tools.safety import ConfirmationManager, SafetyGuard
from alfred.user_settings import SettingsError, SettingsStore


class SettingsPatchBody(BaseModel):
    """Request body for PATCH /api/settings; null resets a setting to its default."""

    settings: dict[str, Any]


class SettingsService:
    """Saves settings and updates components that copied a value at startup."""

    def __init__(
        self,
        store: SettingsStore,
        *,
        agent: Agent,
        client: Any,
        confirm_mgr: ConfirmationManager,
        guards: Iterable[SafetyGuard],
        event_bus: EventBus,
        get_voice_pipeline: Callable[[], Any | None],
        has_active_turn: Callable[[], bool],
    ) -> None:
        self.store = store
        self.settings = store.settings
        self._agent = agent
        self._client = client
        self._confirm_mgr = confirm_mgr
        self._guards = tuple(guards)
        self._event_bus = event_bus
        self._get_voice_pipeline = get_voice_pipeline
        self._has_active_turn = has_active_turn

    async def update(self, changes: dict[str, Any]) -> None:
        """Save changes and apply them, raising an HTTP error if they are rejected."""
        try:
            changed = self.store.update(changes)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=exc.errors) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not save settings: {exc}") from exc
        if changed:
            await self._apply(changed)
            await self._event_bus.broadcast("settings_updated", {"changed": sorted(changed)})

    async def _apply(self, changed: set[str]) -> None:
        settings = self.settings
        if "effort_mode" in changed:
            self._agent.set_effort_mode(settings.effort_mode)
        if "safety.confirm_timeout_seconds" in changed:
            self._confirm_mgr.timeout_seconds = float(settings.safety.confirm_timeout_seconds)
        if changed & {"safety.denied_path_patterns", "safety.blocked_shell_patterns"}:
            for guard in self._guards:
                guard.reload(settings)

        pipeline = self._get_voice_pipeline()
        tts = getattr(pipeline, "tts", None)
        if changed & {"voice.tts_voice", "voice.tts_speed"} and hasattr(tts, "set_voice"):
            tts.set_voice(settings.voice.tts_voice, speed=settings.voice.tts_speed)
        if changed & {"voice.wake_word", "voice.aliases"} and hasattr(
            pipeline, "reload_wake_words"
        ):
            pipeline.reload_wake_words()

        if changed & {"splash.base_url", "splash.model"} and isinstance(
            self._client, SplashClient
        ):
            self._client.set_endpoint(settings.splash.base_url, settings.splash.model)
            # During a turn, the agent switches when the next one starts.
            if not self._has_active_turn():
                await self._client.apply_pending_endpoint()


def register_settings_routes(
    app: FastAPI, service: SettingsService, require_auth: Callable[..., None]
) -> None:
    """Add GET and PATCH /api/settings."""

    @app.get("/api/settings", dependencies=[Depends(require_auth)])
    async def get_settings() -> dict[str, Any]:
        return service.store.describe()

    @app.patch("/api/settings", dependencies=[Depends(require_auth)])
    async def patch_settings(body: SettingsPatchBody) -> dict[str, Any]:
        await service.update(body.settings)
        return service.store.describe()
