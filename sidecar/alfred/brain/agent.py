"""Reasoning effort router and core Agent conversation loop."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from openai import OpenAIError

from alfred.brain.client import SplashClient, ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.config import Settings

VALID_EFFORTS = frozenset({"low", "high", "xhigh"})
VALID_EFFORT_MODES = frozenset({"auto", "low", "high", "xhigh"})

_DEEP_PROMPT_RE = re.compile(
    r"\b("
    r"code|coding|program|script|debug|refactor|architect|architecture|"
    r"plan|planning|design|implement|algorithm|analyze|analysis|review|"
    r"optimize|python|rust|typescript|javascript|sql|function|class|"
    r"bug|error|stack\s*trace|tests?|migration|compare|tradeoffs?|strategy|"
    r"roadmap|spec|step\s+by\s+step|explain\s+in\s+detail"
    r")\b",
    re.IGNORECASE,
)

DeltaCallback = Callable[[str], Awaitable[None] | None]
ToolCallCallback = Callable[[ToolCallRequest], Awaitable[None] | None]

OFFLINE_REPLY = (
    "I'm unable to reach the local Splash server right now (offline or unreachable). "
    "Please verify Splash is running and try again."
)

_LEADING_WINDOW_FILLER_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:alfred[\s,]+)?(?:(?:please|can\s+you|could\s+you|would\s+you|just)\s+)+",
    re.IGNORECASE,
)
_TRAILING_WINDOW_FILLER_RE = re.compile(
    r"(?:[\s,]+(?:please|now|right\s+now|for\s+me|alfred))+$",
    re.IGNORECASE,
)
_DIRECT_ORB_RE = re.compile(
    r"^(?:"
    r"(?:switch|go|move|change|collapse|minimize|shrink|return|drop|flip|put\s+(?:yourself|it)|go\s+back|switch\s+back|move\s+back|back)"
    r"\s+(?:back\s+)?(?:to\s+)?(?:the\s+)?orb(?:\s+(?:view|mode))?"
    r"|(?:show\s+)?(?:the\s+)?orb\s+(?:view|mode)"
    r"|(?:hide|close|minimize|collapse)\s+(?:the\s+)?(?:full\s+)?hud(?:\s+(?:view|window|mode|dashboard))?"
    r")$",
    re.IGNORECASE,
)
_DIRECT_HUD_RE = re.compile(
    r"^(?:"
    r"(?:switch|go|move|change|open|show|expand|restore|bring\s+up|go\s+back|switch\s+back|move\s+back|back)"
    r"\s+(?:back\s+)?(?:to\s+)?(?:the\s+)?(?:full\s+)?hud(?:\s+(?:view|window|mode|dashboard))?"
    r"|(?:the\s+)?(?:full\s+)?hud\s+(?:view|mode|window)"
    r")$",
    re.IGNORECASE,
)


def match_direct_window_mode(user_text: str) -> str | None:
    """Match unambiguous standalone commands to switch Alfred between 'orb' and 'hud'."""
    cleaned = " ".join((user_text or "").strip().split()).rstrip("?.!,;:")
    if not cleaned:
        return None
    for _ in range(2):
        cleaned = _LEADING_WINDOW_FILLER_RE.sub("", cleaned).strip(" ,")
        cleaned = _TRAILING_WINDOW_FILLER_RE.sub("", cleaned).strip(" ,")
    if _DIRECT_ORB_RE.fullmatch(cleaned):
        return "orb"
    if _DIRECT_HUD_RE.fullmatch(cleaned):
        return "hud"
    return None


def resolve_effort(mode: str, user_text: str, input_source: str = "text") -> str:
    """Resolve Splash reasoning_effort from configured mode, prompt, and input source."""
    normalized_mode = (mode or "auto").strip().lower()
    if normalized_mode in VALID_EFFORTS:
        return normalized_mode

    if input_source == "voice":
        return "low"

    text = user_text.strip()
    if (
        "```" in text
        or "\n" in text
        or len(text) > 220
        or _DEEP_PROMPT_RE.search(text) is not None
    ):
        return "high"

    return "low"


async def _emit(callback: Callable[[Any], Any] | None, value: Any) -> None:
    """Invoke a sync or async callback safely."""
    if callback is None:
        return
    result = callback(value)
    if inspect.isawaitable(result):
        await result


@dataclass
class _TurnState:
    cancel_event: asyncio.Event
    active_tool_task: asyncio.Task[str] | None = None


class Agent:
    """Orchestrates memory-injected, effort-routed turns against SplashClient."""

    MAX_TOOL_ROUNDS = 8

    def __init__(
        self,
        client: SplashClient,
        memory: MemoryStore,
        settings: Settings,
        registry: Any | None = None,
        session_id: str | None = None,
    ) -> None:
        self.client = client
        self.memory = memory
        self.settings = settings
        self.registry = registry
        self.session_id = session_id
        self.effort_mode: str = settings.effort_mode
        self._active_turns: dict[str, _TurnState] = {}
        self._turn_lock: asyncio.Lock | None = None
        self._turn_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_turn_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._turn_lock is None or self._turn_lock_loop is not loop:
            self._turn_lock = asyncio.Lock()
            self._turn_lock_loop = loop
        return self._turn_lock

    def set_effort_mode(self, mode: str) -> str:
        """Update the active effort mode (auto, low, high, or xhigh)."""
        normalized = mode.strip().lower()
        if normalized not in VALID_EFFORT_MODES:
            raise ValueError(
                f"Invalid effort mode {mode!r}; expected one of {sorted(VALID_EFFORT_MODES)}"
            )
        self.effort_mode = normalized
        self.settings.effort_mode = normalized  # type: ignore[assignment]
        return normalized

    def cancel(self) -> None:
        """Signal all in-flight and queued turns to stop streaming and tool execution."""
        for turn in list(self._active_turns.values()):
            turn.cancel_event.set()
            task = turn.active_tool_task
            if task is not None and not task.done():
                task.cancel()

    def build_system_prompt(self) -> str:
        """Build the system prompt combining configured persona, active project, and memories."""
        parts = [self.settings.persona.strip()]
        active_project = self.memory.get_kv("active_project")
        if active_project:
            parts.append(f"Active coding project: {active_project}")
        memories = self.memory.list_memories()
        if memories:
            facts_block = "\n".join(f"- [{fact.id}] {fact.content}" for fact in memories)
            parts.append(f"Persistent user memories:\n{facts_block}")
        return "\n\n".join(parts)

    async def run_turn(
        self,
        user_text: str,
        *,
        input_source: str = "text",
        session_id: str | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
    ) -> str:
        """Run one user turn with streaming output and persistent history."""
        turn_id = uuid.uuid4().hex
        cancel_event = asyncio.Event()
        turn = _TurnState(cancel_event=cancel_event)
        self._active_turns[turn_id] = turn

        try:
            async with self._get_turn_lock():
                if cancel_event.is_set():
                    return ""

                sid = session_id or self.session_id
                if sid is None:
                    sid = self.memory.create_session()
                self.session_id = sid

                history = self.memory.get_messages(sid, limit=30)
                self.memory.append_message(sid, "user", user_text)

                direct_mode = match_direct_window_mode(user_text)
                if (
                    direct_mode is not None
                    and self.registry is not None
                    and "set_window_mode" in self.registry.tools
                ):
                    tc = ToolCallRequest(
                        id=f"direct_{uuid.uuid4().hex[:8]}",
                        name="set_window_mode",
                        arguments_json=json.dumps({"mode": direct_mode}),
                    )
                    await _emit(on_tool_call, tc)
                    raw_output = await self._execute_tool_call(tc)
                    try:
                        parsed = json.loads(raw_output)
                    except json.JSONDecodeError:
                        parsed = {}
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        reply = (
                            "Switched to orb view."
                            if direct_mode == "orb"
                            else "Switched to HUD view."
                        )
                    else:
                        err = (
                            parsed.get("error", "desktop UI did not respond")
                            if isinstance(parsed, dict)
                            else "desktop UI did not respond"
                        )
                        reply = f"Couldn't switch view: {err}"
                    await _emit(on_delta, reply)
                    self.memory.append_message(sid, "assistant", reply)
                    return reply

                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": self.build_system_prompt()},
                    *[{"role": msg["role"], "content": msg["content"]} for msg in history],
                    {"role": "user", "content": user_text},
                ]

                effort = resolve_effort(self.effort_mode, user_text, input_source=input_source)
                tools = self.registry.openai_schemas() if self.registry is not None else None

                assistant_parts: list[str] = []

                try:
                    for _ in range(self.MAX_TOOL_ROUNDS):
                        if cancel_event.is_set():
                            break

                        round_text: list[str] = []
                        round_tool_calls: list[ToolCallRequest] = []

                        async for chunk in self.client.stream_chat(
                            messages,
                            effort=effort,
                            tools=tools,
                            cancel_event=cancel_event,
                        ):
                            if cancel_event.is_set():
                                break
                            if chunk.reasoning_delta:
                                await _emit(on_reasoning_delta, chunk.reasoning_delta)
                            if chunk.delta_text:
                                round_text.append(chunk.delta_text)
                                assistant_parts.append(chunk.delta_text)
                                await _emit(on_delta, chunk.delta_text)
                            if chunk.tool_calls:
                                round_tool_calls.extend(chunk.tool_calls)

                        if not round_tool_calls or self.registry is None or cancel_event.is_set():
                            break

                        messages.append(
                            {
                                "role": "assistant",
                                "content": "".join(round_text) or None,
                                "tool_calls": [
                                    {
                                        "id": tc.id,
                                        "type": "function",
                                        "function": {
                                            "name": tc.name,
                                            "arguments": tc.arguments_json,
                                        },
                                    }
                                    for tc in round_tool_calls
                                ],
                            }
                        )

                        for tc in round_tool_calls:
                            if cancel_event.is_set():
                                break
                            await _emit(on_tool_call, tc)
                            tool_task = asyncio.create_task(self._execute_tool_call(tc))
                            turn.active_tool_task = tool_task
                            try:
                                tool_output = await tool_task
                            except asyncio.CancelledError:
                                if cancel_event.is_set():
                                    break
                                raise
                            finally:
                                if turn.active_tool_task is tool_task:
                                    turn.active_tool_task = None
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": tool_output,
                                }
                            )
                except (OpenAIError, httpx.HTTPError, OSError):
                    if not assistant_parts:
                        await _emit(on_delta, OFFLINE_REPLY)
                        self.memory.append_message(sid, "assistant", OFFLINE_REPLY)
                        return OFFLINE_REPLY
                    notice = "\n[Splash connection interrupted.]"
                    assistant_parts.append(notice)
                    await _emit(on_delta, notice)

                reply = "".join(assistant_parts).strip()
                if reply:
                    self.memory.append_message(sid, "assistant", reply)
                return reply
        finally:
            turn.active_tool_task = None
            self._active_turns.pop(turn_id, None)

    async def _execute_tool_call(self, tc: ToolCallRequest) -> str:
        """Execute a tool call through the attached registry if available."""
        if self.registry is None:
            return json.dumps({"error": "No tool registry configured"})
        try:
            args = json.loads(tc.arguments_json) if tc.arguments_json else {}
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"Invalid tool arguments JSON: {exc}"})

        result = self.registry.execute(tc.name, args)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)
