"""Async OpenAI-compatible client for the local Splash inference server."""

from __future__ import annotations

import asyncio
import base64
import inspect
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from alfred.config import Settings


class SplashStatus(BaseModel):
    """Health and capability status reported by Splash /v1/models."""

    online: bool
    model: str
    vision: bool = False
    reasoning_efforts: list[str] = Field(default_factory=list)
    context_length: int | None = None
    error: str | None = None


class ToolCallRequest(BaseModel):
    """Completed tool-call request accumulated from streamed deltas."""

    id: str
    name: str
    arguments_json: str


class ChatChunk(BaseModel):
    """Normalized streaming chunk yielded by SplashClient.stream_chat."""

    delta_text: str = ""
    reasoning_delta: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str | None = None


@dataclass
class _ToolCallAccumulator:
    """Mutable buffer for accumulating streamed OpenAI tool-call deltas."""

    id: str = ""
    name: str = ""
    arguments_parts: list[str] = field(default_factory=list)

    def to_request(self, index: int) -> ToolCallRequest:
        return ToolCallRequest(
            id=self.id or f"call_{index}",
            name=self.name,
            arguments_json="".join(self.arguments_parts),
        )


def _extract_reasoning_delta(delta: Any) -> str:
    """Extract reasoning token text across Splash/vLLM/OpenAI delta shapes."""
    for attr in ("reasoning_content", "reasoning"):
        value = getattr(delta, attr, None)
        if isinstance(value, str) and value:
            return value
    extra = getattr(delta, "model_extra", None)
    if isinstance(extra, dict):
        for key in ("reasoning_content", "reasoning"):
            value = extra.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _context_length(model: dict[str, Any]) -> int | None:
    """Read the context size from a model entry, whichever common name the server uses."""
    for key in ("context_length", "max_model_len", "max_context_length"):
        value = model.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


async def _close_stream(stream: Any) -> None:
    """Best-effort close of an async OpenAI stream."""
    close_fn = getattr(stream, "close", None)
    if callable(close_fn):
        result = close_fn()
        if inspect.isawaitable(result):
            await result


class SplashClient:
    """Async client wrapping Splash's local OpenAI-compatible HTTP endpoints."""

    def __init__(self, settings: Settings, profile: str | None = None) -> None:
        self.settings = settings
        if profile and profile in settings.splash.profiles:
            prof = settings.splash.profiles[profile]
            self.base_url = prof.base_url
            self.model = prof.model
        else:
            self.base_url = settings.splash.base_url
            self.model = settings.splash.model
        self.timeout_seconds = settings.splash.timeout_seconds
        self._client = self._build_client()
        self._pending_endpoint: tuple[str, str] | None = None
        self._context_length: int | None = None
        self._context_length_known = False

    def _build_client(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            base_url=self.base_url,
            api_key="splash",
            timeout=self.timeout_seconds,
            max_retries=0,
        )

    def set_endpoint(self, base_url: str, model: str) -> None:
        """Request a new server and model, used once apply_pending_endpoint is called."""
        self._pending_endpoint = (base_url, model)

    async def apply_pending_endpoint(self) -> None:
        """Switch to a requested endpoint. Call between turns so a turn never changes model."""
        if self._pending_endpoint is None:
            return
        self.base_url, self.model = self._pending_endpoint
        self._pending_endpoint = None
        self._context_length_known = False
        previous, self._client = self._client, self._build_client()
        await previous.close()

    async def aclose(self) -> None:
        """Close underlying HTTP connections."""
        await self._client.close()

    async def get_context_length(self) -> int | None:
        """Return the model's context size in tokens, or None if the server doesn't say."""
        if not self._context_length_known:
            status = await self.check_health()
            self._context_length = status.context_length
            self._context_length_known = status.online
        return self._context_length

    async def check_health(self) -> SplashStatus:
        """Query Splash /v1/models and return status without raising on failure."""
        models_url = f"{self.base_url.rstrip('/')}/models"
        timeout = min(self.timeout_seconds, 5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as http:
                response = await http.get(models_url)
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            return SplashStatus(
                online=False,
                model=self.model,
                vision=False,
                reasoning_efforts=[],
                error=str(exc),
            )

        entries = payload.get("data") or []
        if not isinstance(entries, list) or not entries:
            return SplashStatus(
                online=False,
                model=self.model,
                vision=False,
                reasoning_efforts=[],
                error="Splash returned no active models",
            )

        selected = next(
            (item for item in entries if isinstance(item, dict) and item.get("id") == self.model),
            entries[0] if isinstance(entries[0], dict) else {},
        )
        modalities = selected.get("input_modalities") or []
        vision = bool(selected.get("vision", False)) or (
            isinstance(modalities, list) and "image" in modalities
        )
        reasoning = selected.get("reasoning") or {}
        raw_efforts = reasoning.get("efforts") if isinstance(reasoning, dict) else []
        efforts = [str(e) for e in raw_efforts] if isinstance(raw_efforts, list) else []

        return SplashStatus(
            online=True,
            model=str(selected.get("id") or self.model),
            vision=vision,
            reasoning_efforts=efforts,
            context_length=_context_length(selected),
            error=None,
        )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        effort: str = "low",
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[ChatChunk]:
        """Stream chat completion deltas and accumulated tool calls from Splash."""
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "extra_body": {"reasoning_effort": effort},
        }
        if tools:
            kwargs["tools"] = tools
        if temperature is not None:
            kwargs["temperature"] = temperature

        stream = await self._client.chat.completions.create(**kwargs)
        accumulators: dict[int, _ToolCallAccumulator] = {}
        finish_reason: str | None = None

        try:
            async for raw_chunk in stream:
                if cancel_event is not None and cancel_event.is_set():
                    break

                choices = getattr(raw_chunk, "choices", None) or []
                if not choices:
                    continue

                choice = choices[0]
                finish_reason = getattr(choice, "finish_reason", None) or finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue

                delta_text = getattr(delta, "content", None) or ""
                reasoning_delta = _extract_reasoning_delta(delta)

                raw_tool_calls = getattr(delta, "tool_calls", None) or []
                for idx_fallback, tc in enumerate(raw_tool_calls):
                    tc_index = getattr(tc, "index", None)
                    index = int(tc_index) if tc_index is not None else idx_fallback
                    acc = accumulators.setdefault(index, _ToolCallAccumulator())
                    tc_id = getattr(tc, "id", None)
                    if tc_id:
                        acc.id = tc_id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        fn_name = getattr(fn, "name", None)
                        if fn_name:
                            acc.name += fn_name
                        fn_args = getattr(fn, "arguments", None)
                        if fn_args:
                            acc.arguments_parts.append(fn_args)

                if delta_text or reasoning_delta:
                    yield ChatChunk(delta_text=delta_text, reasoning_delta=reasoning_delta)

            if (accumulators or finish_reason) and (
                cancel_event is None or not cancel_event.is_set()
            ):
                completed = [accumulators[idx].to_request(idx) for idx in sorted(accumulators)]
                yield ChatChunk(tool_calls=completed, finish_reason=finish_reason)
        finally:
            await _close_stream(stream)

    async def complete_vision(
        self,
        prompt: str,
        images_jpeg: list[bytes],
        *,
        system_prompt: str | None = None,
        effort: str = "low",
        max_tokens: int | None = None,
    ) -> str:
        """Send one or more JPEG screenshots to Splash's multimodal chat endpoint."""
        content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for raw_jpeg in images_jpeg:
            encoded = base64.b64encode(raw_jpeg).decode("ascii")
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                }
            )

        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": content_parts})

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "extra_body": {"reasoning_effort": effort},
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens

        response = await self._client.chat.completions.create(**kwargs)
        choices = getattr(response, "choices", None) or []
        if not choices:
            return ""
        message = getattr(choices[0], "message", None)
        return (getattr(message, "content", None) or "").strip()
