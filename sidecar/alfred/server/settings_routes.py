"""Settings REST routes, and applying saved changes to running components."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from alfred.brain.agent import Agent
from alfred.brain.client import (
    LLMClient,
    auth_headers,
    find_model,
    model_not_found_message,
)
from alfred.server.ws import EventBus
from alfred.tools.safety import ConfirmationManager, SafetyGuard
from alfred.user_settings import SECRET_MASK, SETTING_SPECS, SettingsError, SettingsStore


# Settings the model client copies, so changing one means reconnecting.
_LISTENING_KEYS = {
    "voice.wake_word",
    "voice.aliases",
    "voice.wake_sensitivity",
    "voice.listen_for",
}
_ENDPOINT_KEYS = frozenset(
    {
        "llm.base_url",
        "llm.model",
        "llm.api_key",
        "llm.vision",
        "llm.context_length",
    }
)


class SettingsPatchBody(BaseModel):
    """Request body for PATCH /api/settings; null resets a setting to its default."""

    settings: dict[str, Any]


class ModelTestBody(BaseModel):
    """Request body for POST /api/settings/test-model."""

    base_url: str
    model: str
    # Left out or masked to use the saved key.
    api_key: str | None = None


def _same_server(first: str, second: str) -> bool:
    """Return whether two addresses share a scheme, host and port."""
    default_ports = {"http": 80, "https": 443}
    try:
        origins = [
            (url.scheme, url.hostname, url.port or default_ports.get(url.scheme))
            for url in (urlsplit(first), urlsplit(second))
        ]
    except ValueError:
        return False
    return origins[0] == origins[1]


async def check_model_server(
    base_url: str,
    model: str,
    *,
    api_key: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Report whether a model server responds and offers the named model."""
    try:
        async with httpx.AsyncClient(timeout=5.0, transport=transport) as http:
            response = await http.get(
                f"{base_url.rstrip('/')}/models", headers=auth_headers(api_key)
            )
            response.raise_for_status()
            entries = response.json()["data"]
            if any("id" not in entry for entry in entries):
                raise ValueError("model entries need an id")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            reason = "did not accept this API key" if api_key else "requires an API key"
            return {"ok": False, "message": f"The server {reason}."}
        return {"ok": False, "message": f"The server returned an error ({exc.response.status_code})."}
    except httpx.HTTPError:
        return {"ok": False, "message": "No model server responded at this address."}
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "message": "This address is not a compatible model server."}
    if find_model(entries, model.strip()) is None:
        return {"ok": False, "message": f"Connected. {model_not_found_message(entries, model.strip())}"}
    return {"ok": True, "message": "Connected, and the model is available."}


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
        if "llm.base_url" in changes and "llm.api_key" not in changes and self.settings.llm.api_key:
            new_url = changes["llm.base_url"] or self.store.default("llm.base_url")
            # A key belongs to one server, so never send it to another.
            if not _same_server(str(new_url), self.settings.llm.base_url):
                changes = {**changes, "llm.api_key": ""}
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
        if changed & _LISTENING_KEYS and hasattr(pipeline, "reload_listening"):
            pipeline.reload_listening()

        if changed & _ENDPOINT_KEYS and isinstance(self._client, LLMClient):
            self._client.set_endpoint(
                settings.llm.base_url, settings.llm.model, settings.llm.api_key
            )
            # During a turn, the agent switches when the next one starts.
            if not self._has_active_turn():
                await self._client.apply_pending_endpoint()


def register_settings_routes(
    app: FastAPI, service: SettingsService, require_auth: Callable[..., None]
) -> None:
    """Add the /api/settings routes."""

    @app.get("/api/settings", dependencies=[Depends(require_auth)])
    async def get_settings() -> dict[str, Any]:
        return service.store.describe()

    @app.patch("/api/settings", dependencies=[Depends(require_auth)])
    async def patch_settings(body: SettingsPatchBody) -> dict[str, Any]:
        await service.update(body.settings)
        return service.store.describe()

    @app.post("/api/settings/test-model", dependencies=[Depends(require_auth)])
    async def test_model(body: ModelTestBody) -> dict[str, Any]:
        try:
            base_url = SETTING_SPECS["llm.base_url"].validate(body.base_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"llm.base_url": str(exc)}) from exc
        saved = service.settings.llm
        api_key = saved.api_key if _same_server(base_url, saved.base_url) else ""
        if body.api_key is not None and body.api_key != SECRET_MASK:
            try:
                api_key = SETTING_SPECS["llm.api_key"].validate(body.api_key)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail={"llm.api_key": str(exc)}) from exc
        return await check_model_server(base_url, body.model, api_key=api_key)
