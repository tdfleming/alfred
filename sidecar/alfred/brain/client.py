"""Async OpenAI-compatible client for the local Splash inference server."""

from __future__ import annotations

import asyncio
import base64
import inspect
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from openai import AsyncOpenAI, BadRequestError, UnprocessableEntityError
from pydantic import BaseModel, Field

from alfred.config import Settings


# Reasoning efforts servers may offer, from least to most.
_EFFORT_SCALE = ("minimal", "low", "medium", "high", "xhigh", "max")


class VisionUnsupportedError(RuntimeError):
    """The configured model is known not to accept images."""


class SplashStatus(BaseModel):
    """Health and capability status reported by Splash /v1/models."""

    online: bool
    model: str
    # None means the server doesn't say.
    vision: bool | None = None
    reasoning_efforts: list[str] = Field(default_factory=list)
    context_length: int | None = None
    # A missing model leaves `online` true: some servers accept any model name.
    problem: Literal["unreachable", "key_rejected", "bad_response", "model_not_found"] | None = None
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


def _vision_support(model: dict[str, Any]) -> bool | None:
    """Read whether a model accepts images, or None if the server doesn't say."""
    flag = model.get("vision")
    modalities = model.get("input_modalities")
    if flag is True or (isinstance(modalities, list) and "image" in modalities):
        return True
    return False if flag is False or isinstance(modalities, list) else None


def auth_headers(api_key: str) -> dict[str, str]:
    """Return the authorization header for a model server, if it needs one."""
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def find_model(entries: list[Any], name: str) -> dict[str, Any] | None:
    """Find a model in a server's list, allowing for Ollama's implied ":latest" tag."""
    for wanted in (name, f"{name}:latest"):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("id") == wanted:
                return entry
    return None


def model_not_found_message(entries: list[Any], name: str) -> str:
    """Explain that a server doesn't list a model, naming some that it does."""
    names = [str(entry["id"]) for entry in entries if isinstance(entry, dict) and "id" in entry]
    return f"The model {name!r} was not found. Available: {', '.join(names[:10]) or 'none'}."


def closest_effort(wanted: str, offered: list[str]) -> str:
    """Return the offered effort nearest to the wanted one, preferring less when tied."""
    known = [effort for effort in _EFFORT_SCALE if effort in offered]
    if wanted in offered or wanted not in _EFFORT_SCALE or not known:
        return wanted
    target = _EFFORT_SCALE.index(wanted)
    return min(known, key=lambda effort: abs(_EFFORT_SCALE.index(effort) - target))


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
        self.api_key = settings.splash.api_key
        self.timeout_seconds = settings.splash.timeout_seconds
        self._client = self._build_client()
        self._pending_endpoint: tuple[str, str, str] | None = None
        # Last complete answer from the current endpoint about the configured model.
        self._known_status: SplashStatus | None = None
        self._rejected_efforts: set[str] = set()

    def _build_client(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            base_url=self.base_url,
            # The SDK requires a value even when the server doesn't.
            api_key=self.api_key or "not-needed",
            timeout=self.timeout_seconds,
            max_retries=0,
        )

    def set_endpoint(self, base_url: str, model: str, api_key: str = "") -> None:
        """Request a new server and model, used once apply_pending_endpoint is called."""
        self._pending_endpoint = (base_url, model, api_key)

    async def apply_pending_endpoint(self) -> None:
        """Switch to a requested endpoint. Call between turns so a turn never changes model."""
        if self._pending_endpoint is None:
            return
        self.base_url, self.model, self.api_key = self._pending_endpoint
        self._pending_endpoint = None
        self._known_status = None
        self._rejected_efforts.clear()
        previous, self._client = self._client, self._build_client()
        await previous.close()

    async def aclose(self) -> None:
        """Close underlying HTTP connections."""
        await self._client.close()

    async def get_context_length(self) -> int | None:
        """Return the model's context size in tokens, or None if it isn't known."""
        status = self._known_status or await self.check_health()
        return status.context_length

    async def check_health(self) -> SplashStatus:
        """Query /v1/models and return status without raising on failure."""
        endpoint = self._client
        status = await self._fetch_status()
        # The endpoint may have changed while waiting.
        if status.problem is None and endpoint is self._client:
            self._known_status = status
        return status

    async def _fetch_status(self) -> SplashStatus:
        model = self.model
        overrides = self.settings.splash
        vision = None if overrides.vision == "auto" else overrides.vision == "supported"
        context_length = overrides.context_length or None

        def failed(problem: Any, error: str, *, online: bool = False) -> SplashStatus:
            return SplashStatus(
                online=online,
                model=model,
                vision=vision,
                context_length=context_length,
                problem=problem,
                error=error,
            )

        models_url = f"{self.base_url.rstrip('/')}/models"
        timeout = min(self.timeout_seconds, 5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as http:
                response = await http.get(models_url, headers=auth_headers(self.api_key))
                response.raise_for_status()
                entries = response.json()["data"] or []
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                return failed("key_rejected", "The model server did not accept the API key.")
            return failed("bad_response", str(exc))
        except (ValueError, KeyError, TypeError):
            return failed("bad_response", "This address is not a compatible model server.")
        except Exception as exc:
            return failed("unreachable", str(exc))
        if not isinstance(entries, list):
            return failed("bad_response", "This address is not a compatible model server.")

        selected = find_model(entries, model)
        if selected is None:
            return failed("model_not_found", model_not_found_message(entries, model), online=True)

        reasoning = selected.get("reasoning") or {}
        raw_efforts = reasoning.get("efforts") if isinstance(reasoning, dict) else []
        return SplashStatus(
            online=True,
            model=model,
            vision=_vision_support(selected) if vision is None else vision,
            reasoning_efforts=[str(e) for e in raw_efforts] if isinstance(raw_efforts, list) else [],
            context_length=context_length or _context_length(selected),
        )

    async def _create(self, effort: str, **kwargs: Any) -> Any:
        """Start a completion, lowering or dropping the effort if the server rejects it.

        Many servers support reasoning_effort without saying so, and others refuse requests that
        include it, so trying is the only way to find out.
        """
        offered = self._known_status.reasoning_efforts if self._known_status else []
        choice = closest_effort(effort, offered)
        attempts = [choice, "high"] if choice in ("xhigh", "max") else [choice]
        rejected_efforts = self._rejected_efforts
        rejected: list[str] = []
        for attempt in attempts:
            if attempt in rejected_efforts:
                continue
            try:
                response = await self._client.chat.completions.create(
                    **kwargs, extra_body={"reasoning_effort": attempt}
                )
            except (BadRequestError, UnprocessableEntityError):
                rejected.append(attempt)
                continue
            rejected_efforts.update(rejected)
            return response
        response = await self._client.chat.completions.create(**kwargs)
        # Only now is it clear that the effort was the problem, not the request itself.
        rejected_efforts.update(rejected)
        return response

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
        }
        if tools:
            kwargs["tools"] = tools
        if temperature is not None:
            kwargs["temperature"] = temperature

        stream = await self._create(effort, **kwargs)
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
        if self._known_status is not None and self._known_status.vision is False:
            raise VisionUnsupportedError(f"The model {self.model!r} can't read images.")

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
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens

        response = await self._create(effort, **kwargs)
        choices = getattr(response, "choices", None) or []
        if not choices:
            return ""
        message = getattr(choices[0], "message", None)
        return (getattr(message, "content", None) or "").strip()
