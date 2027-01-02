"""Reasoning effort router and core Agent conversation loop."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError

from alfred.brain.client import LLMClient, ToolCallRequest
from alfred.brain.history import OMITTED_NOTE, history_budget, select_history
from alfred.brain.memory import MemoryStore, loaded_memories
from alfred.brain.new_chat import match_new_chat
from alfred.brain.steps import NOT_KEPT, approval, step_view
from alfred.config import Settings
from alfred.tools.registry import StepReport, Turn, current_step, current_turn
from alfred.tools.skills import Skill, SkillStore, skills_prompt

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
# Given a finished step as the window shows it, with the ID of its call.
StepCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
DraftDiscardedCallback = Callable[[], Awaitable[None] | None]
# Given the new chat's ID, if it has one yet, and what to do there.
NewChatCallback = Callable[[str | None, str], Awaitable[None] | None]

NEW_CHAT_REPLY = "A new chat. What can I do for you?"

OFFLINE_REPLY = (
    "I'm unable to reach the model server right now (offline or unreachable). "
    "Please check that it is running, and its address in Settings, then try again."
)

INTERRUPTED_NOTICE = "[Model server connection interrupted.]"
CUT_OFF_NOTICE = "[Reply cut off: the model reached its output limit.]"
EMPTY_REPLY = "I didn't manage to come up with an answer. Please try asking again."
OUTPUT_LIMIT_REPLY = (
    "I ran out of output space before finishing, so I stopped there. "
    "Please try a smaller request."
)
ROUND_LIMIT_REPLY = (
    "I've used all the tool steps I'm allowed in one turn and haven't finished. "
    "Ask me to continue and I'll pick up from here."
)
STOPPED_NOTE = "(Stopped before replying.)"

# Always part of the prompt, whatever persona the user has set. Changes here should be measured
# with the evaluations (docs/evaluations.md).
RULES = """Rules:
- You can act only by calling tools. Saving, remembering, opening, changing or sending anything takes a tool call every time, however small the request.
- Say something is done only if a tool result in this turn shows it. Otherwise say plainly that it is not done.
- Pass on every detail the user gives, such as a project, folder or person, as the matching tool argument.
- You cannot start or clear a chat yourself. If asked, tell the user to say or type "Start a new chat"."""
# The opening of a reply that reports finished work. Checked only if no tool was used.
_CLAIMS_DONE_RE = re.compile(
    r"\b(?:done|saved|noted|stored|remembered|sent|opened|closed|deleted|removed|created|added|"
    r"updated|changed|moved|scheduled|started|(?:is|now|volume|timer) set)\b",
    re.IGNORECASE,
)
_CLAIM_OPENING_CHARS = 120
CLAIM_CHECK = (
    "(Automatic check, not from the user: you used no tools for the last message, so nothing was "
    "done. If it asked for an action, call the tool for it now. If not, answer it again. Do not "
    "mention this check.)"
)
# Added to a spoken request only, and not saved with the chat.
VOICE_NOTE = (
    "(Spoken request: your reply will be read aloud. Answer in one to three short sentences of "
    "plain speech, without lists, headings or Markdown. Offer more detail instead of giving it.)"
)

# Limits for tool activity remembered between turns.
_RECORD_RESULT_CHARS = 500
_RECORD_ARG_CHARS = 200
_RECORD_SUMMARY_CHARS = 300
_SHORTENED = "… [shortened]"

# How much a turn may hold of earlier views of a page, about 20,000 tokens.
_MAX_VIEW_CHARS = 60_000
_OLD_VIEW = "[An earlier view, no longer shown. The page has changed since.]"

_TYPED_SKILL_RE = re.compile(r"\s*/([a-z0-9-]+)(?=\s|$)")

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
    """Resolve the reasoning effort from configured mode, prompt, and input source."""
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


def _failure_reply(exc: Exception) -> str:
    """Explain why a completion failed, so a refusal isn't mistaken for a stopped server."""
    if isinstance(exc, APITimeoutError):
        return "The model server took too long to respond. Please try again."
    if isinstance(exc, APIStatusError):
        code = exc.status_code
        if code in (401, 403):
            return "The model server did not accept the API key. Please check it in Settings."
        if code == 404:
            return (
                "The model server could not find the model or address. "
                "Please check both in Settings."
            )
        detail = " ".join(exc.message.split())[:200]
        if code >= 500:
            return f"The model server had a problem ({code}): {detail}"
        return f"The model server refused the request ({code}): {detail}"
    if isinstance(exc, OpenAIError) and not isinstance(exc, APIConnectionError):
        return f"The model server reported an error: {' '.join(str(exc).split())[:200]}"
    return OFFLINE_REPLY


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
    session_id: str | None = None
    user_text: str = ""
    active_tool_task: asyncio.Task[str] | None = None
    # About the latest tool call.
    step: StepReport = field(default_factory=StepReport)


@dataclass
class _Round:
    """Everything one model completion produced."""

    text: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    finish_reason: str | None = None
    failed: bool = False


@dataclass
class _TurnIO:
    """Per-turn callbacks and whether draft text must be held back from the caller."""

    hold_drafts: bool
    on_delta: DeltaCallback | None = None
    on_reasoning_delta: DeltaCallback | None = None
    on_tool_call: ToolCallCallback | None = None
    on_draft_discarded: DraftDiscardedCallback | None = None
    on_step: StepCallback | None = None


def _shorten(value: Any, limit: int) -> Any:
    """Recursively trim long strings so a stored value stays small but well-formed."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + _SHORTENED
    if isinstance(value, dict):
        return {key: _shorten(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten(item, limit) for item in value]
    return value


def _drop_old_views(messages: list[dict[str, Any]], live: set[str]) -> None:
    """Drop earlier views of something that has changed since, once they take up too much room.

    About half go at once, since the model has to read everything after a change again.
    """
    views = [
        message
        for message in messages
        if message.get("tool_call_id") in live and message["content"] != _OLD_VIEW
    ]
    total = sum(len(message["content"]) for message in views)
    if total <= _MAX_VIEW_CHARS:
        return
    for message in views[:-1]:
        total -= len(message["content"])
        message["content"] = _OLD_VIEW
        if total <= _MAX_VIEW_CHARS // 2:
            return


def _choose_sources(records: list[dict[str, Any]], reply: str) -> None:
    """Of the files a search returned, keep those the reply names, or else the best match.

    A page number is added only if the reply gives it. Only things tools really returned can be
    listed, whatever the reply says.
    """
    said = reply.casefold()
    for record in records:
        found = record.pop("sources", [])
        if any("name" in item for item in found):
            found = [item for item in found if item["name"].casefold() in said] or found[:1]
        kept: dict[str, dict[str, str]] = {}
        for item in found:
            where = item.get("url") or item["path"]
            source = {key: item[key] for key in ("title", "url", "path") if key in item}
            page = item.get("page")
            if page and re.search(rf"\bpage {page}\b", said):
                kept[where] = {**source, "title": f"{item['title']}, page {page}"}
            kept.setdefault(where, source)
        if kept:
            record["sources"] = list(kept.values())


def _tool_status(output: str) -> str:
    """Classify a raw tool result as 'ok' or a failure status."""
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError:
        return "ok"
    if not isinstance(parsed, dict):
        return "ok"
    if parsed.get("error") or parsed.get("ok") is False:
        return str(parsed.get("status") or "error")
    return "error" if parsed.get("exit_code") else "ok"


def _replay_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expand stored messages into chat messages, restoring each turn's tool calls."""
    messages: list[dict[str, Any]] = []
    for msg in history:
        for idx, record in enumerate(msg.get("tool_records") or []):
            call_id = f"past_{msg['id']}_{idx}"
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": record["name"],
                                "arguments": json.dumps(record["arguments"], ensure_ascii=False),
                            },
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(
                        {"status": record["status"], "result": record["result"]},
                        ensure_ascii=False,
                    ),
                }
            )
        messages.append({"role": msg["role"], "content": msg["content"]})
    return messages


class Agent:
    """Orchestrates memory-injected, effort-routed turns against LLMClient."""

    MAX_TOOL_ROUNDS = 8
    # Skills describe longer tasks.
    MAX_SKILL_ROUNDS = 16
    # Using a website takes a step for each page and press.
    MAX_LIVE_ROUNDS = 32

    def __init__(
        self,
        client: LLMClient,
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
        parts = [self.settings.persona.strip(), RULES]
        active_project = self.memory.get_kv("active_project")
        if active_project:
            parts.append(f"Active coding project: {active_project}")
        memories = self.memory.list_memories()
        loaded = loaded_memories(memories)
        if memories:
            lines = [f"- [{fact.id}] {fact.content}" for fact in loaded]
            if hidden := len(memories) - len(loaded):
                lines.append(
                    f"({hidden} more not shown here. If one may matter, look it up with "
                    "search_history.)"
                )
            parts.append("\n".join(["Persistent user memories:", *lines]))
        if skills := skills_prompt(self._active_skills()):
            parts.append(skills)
        if (services := getattr(self.registry, "services", None)) is not None:
            parts.append(services.prompt())
        # Last, so that a new day changes as little of the prompt as possible.
        parts.append(f"Today is {datetime.now():%A, %-d %B %Y}.")
        return "\n\n".join(parts)

    def _active_skills(self) -> dict[str, Skill]:
        """Return the skills that can be used, if this agent has the tool for them."""
        if "use_skill" not in getattr(self.registry, "tools", {}):
            return {}
        return SkillStore(self.settings, self.memory).active()

    def _typed_skill(self, user_text: str) -> ToolCallRequest | None:
        """Return a call for the skill named by a message such as "/research heat pumps"."""
        match = _TYPED_SKILL_RE.match(user_text)
        if match is None or match[1] not in self._active_skills():
            return None
        return ToolCallRequest(
            id=f"typed_{uuid.uuid4().hex[:8]}",
            name="use_skill",
            arguments_json=json.dumps({"name": match[1]}),
        )

    async def run_turn(
        self,
        user_text: str,
        *,
        input_source: str = "text",
        session_id: str | None = None,
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
        on_draft_discarded: DraftDiscardedCallback | None = None,
        on_step: StepCallback | None = None,
        on_new_chat: NewChatCallback | None = None,
    ) -> str:
        """Run one user turn with streaming output and persistent history.

        Text the model writes before calling a tool is a draft, not an answer: it may claim an
        action that then fails. Drafts are left out of the reply and history. Text streams live
        only if on_draft_discarded is given, which is called when streamed text must be
        withdrawn; otherwise (e.g. speech) each completion is held until it is known to be final.
        """
        turn_id = uuid.uuid4().hex
        cancel_event = asyncio.Event()
        turn = _TurnState(cancel_event=cancel_event, user_text=user_text)
        self._active_turns[turn_id] = turn

        try:
            async with self._get_turn_lock():
                if cancel_event.is_set():
                    return ""
                if isinstance(self.client, LLMClient):
                    await self.client.apply_pending_endpoint()

                sid = session_id or self.session_id
                new_request = match_new_chat(user_text)
                if new_request is not None:
                    # As with the window's button, an empty chat is not saved.
                    sid = self.memory.create_session() if new_request else None
                    self.session_id = sid
                    if on_new_chat is not None:
                        result = on_new_chat(sid, new_request)
                        if inspect.isawaitable(result):
                            await result
                    if not new_request:
                        await _emit(on_delta, NEW_CHAT_REPLY)
                        return NEW_CHAT_REPLY
                    user_text = new_request
                if sid is None:
                    sid = self.memory.create_session()
                self.session_id = sid
                turn.session_id = sid
                # Tools run in tasks started from here, which see this too.
                current_turn.set(Turn(turn_id, sid))

                context_length = None
                if isinstance(self.client, LLMClient):
                    context_length = await self.client.get_context_length()
                history, omitted = select_history(
                    self.memory.get_messages(sid, include_tool_records=True),
                    history_budget(context_length),
                )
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
                    raw_output = await self._execute_tool_call(tc, turn)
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
                    record = self._record_tool(tc, raw_output, turn.step)
                    await _emit(on_step, step_view(record, tc.id))
                    await _emit(on_delta, reply)
                    self.memory.append_message(sid, "assistant", reply, tool_records=[record])
                    return reply

                system_prompt = self.build_system_prompt()
                if omitted:
                    system_prompt += f"\n\n{OMITTED_NOTE}"
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": system_prompt},
                    *_replay_history(history),
                    {
                        "role": "user",
                        "content": f"{user_text}\n\n{VOICE_NOTE}"
                        if input_source == "voice"
                        else user_text,
                    },
                ]

                effort = resolve_effort(self.effort_mode, user_text, input_source=input_source)
                tools = self.registry.openai_schemas() if self.registry is not None else None

                io = _TurnIO(
                    hold_drafts=on_draft_discarded is None,
                    on_delta=on_delta,
                    on_reasoning_delta=on_reasoning_delta,
                    on_tool_call=on_tool_call,
                    on_draft_discarded=on_draft_discarded,
                    on_step=on_step,
                )
                records: list[dict[str, Any]] = []
                reply = ""
                try:
                    if typed := self._typed_skill(user_text):
                        await self._run_tools(
                            messages, _Round(tool_calls=[typed]), turn, io, records
                        )
                    reply = await self._run_rounds(messages, effort, tools, turn, io, records)
                finally:
                    # Also on cancellation: tools that ran must be remembered.
                    _choose_sources(records, reply)
                    if reply or records:
                        self.memory.append_message(
                            sid, "assistant", reply or STOPPED_NOTE, tool_records=records
                        )
                return reply
        finally:
            turn.active_tool_task = None
            self._active_turns.pop(turn_id, None)

    async def _run_rounds(
        self,
        messages: list[dict[str, Any]],
        effort: str,
        tools: list[dict[str, Any]] | None,
        turn: _TurnState,
        io: _TurnIO,
        records: list[dict[str, Any]],
    ) -> str:
        """Alternate completions and tool calls until there is a final reply ("" if cancelled)."""
        retried_empty = False
        checked_claim = False
        tool_rounds = 0

        def other_tools_used() -> bool:
            return any(record["name"] != "use_skill" for record in records)

        def most_rounds() -> int:
            names = {record["name"] for record in records}
            if any(self._is_live(name) for name in names):
                return self.MAX_LIVE_ROUNDS
            return self.MAX_SKILL_ROUNDS if "use_skill" in names else self.MAX_TOOL_ROUNDS

        while tool_rounds < most_rounds():
            if turn.cancel_event.is_set():
                return ""
            rnd = await self._stream_round(messages, effort, tools, turn, io)
            text = rnd.text.strip()

            if turn.cancel_event.is_set():
                # Held text was never delivered, so it is not part of the conversation.
                return "" if io.hold_drafts else text

            if rnd.failed:
                if not text and not records:
                    return await self._say(io, rnd.failed)
                await self._release(io, rnd)
                reason = INTERRUPTED_NOTICE if rnd.failed == OFFLINE_REPLY else f"[{rnd.failed}]"
                notice = await self._say(io, f"\n{reason}" if text else reason)
                return f"{text}{notice}"

            if rnd.tool_calls and self.registry is not None:
                if text and not io.hold_drafts:
                    await self._discard_draft(io)
                if rnd.finish_reason == "length":
                    # The last call may be missing arguments, so running it is unsafe.
                    return await self._say(io, OUTPUT_LIMIT_REPLY)
                tool_rounds += 1
                await self._run_tools(messages, rnd, turn, io, records)
                continue

            if (
                text
                and tools
                and not other_tools_used()
                and not checked_claim
                and rnd.finish_reason != "length"
                and _CLAIMS_DONE_RE.search(text[:_CLAIM_OPENING_CHARS])
            ):
                checked_claim = True
                if not io.hold_drafts:
                    await self._discard_draft(io)
                messages.append({"role": "assistant", "content": text})
                messages.append({"role": "user", "content": CLAIM_CHECK})
                continue

            if text:
                await self._release(io, rnd)
                if rnd.finish_reason == "length":
                    text += await self._say(io, f"\n{CUT_OFF_NOTICE}")
                return text

            if rnd.finish_reason == "length":
                return await self._say(io, OUTPUT_LIMIT_REPLY)
            if retried_empty:
                return await self._say(io, EMPTY_REPLY)
            # Qwen4 sometimes ends a turn while still thinking; sampling again usually recovers.
            retried_empty = True

        return await self._say(io, ROUND_LIMIT_REPLY)

    async def _stream_round(
        self,
        messages: list[dict[str, Any]],
        effort: str,
        tools: list[dict[str, Any]] | None,
        turn: _TurnState,
        io: _TurnIO,
    ) -> _Round:
        """Stream one completion, forwarding text live unless drafts are held."""
        rnd = _Round()
        try:
            async for chunk in self.client.stream_chat(
                messages, effort=effort, tools=tools, cancel_event=turn.cancel_event
            ):
                if turn.cancel_event.is_set():
                    break
                if chunk.reasoning_delta:
                    rnd.reasoning += chunk.reasoning_delta
                    await _emit(io.on_reasoning_delta, chunk.reasoning_delta)
                if chunk.delta_text:
                    rnd.text += chunk.delta_text
                    if not io.hold_drafts:
                        await _emit(io.on_delta, chunk.delta_text)
                rnd.tool_calls.extend(chunk.tool_calls)
                rnd.finish_reason = chunk.finish_reason or rnd.finish_reason
        except (OpenAIError, httpx.HTTPError, OSError) as exc:
            rnd.failed = _failure_reply(exc)
        return rnd

    @staticmethod
    async def _discard_draft(io: _TurnIO) -> None:
        """Tell the caller to withdraw text it has already shown."""
        if io.on_draft_discarded is not None:
            result = io.on_draft_discarded()
            if inspect.isawaitable(result):
                await result

    @staticmethod
    async def _say(io: _TurnIO, text: str) -> str:
        """Deliver text written by Alfred itself rather than the model."""
        await _emit(io.on_delta, text)
        return text

    @staticmethod
    async def _release(io: _TurnIO, rnd: _Round) -> None:
        """Deliver a completion's text now that it is known to be final, if it was held."""
        if io.hold_drafts and rnd.text:
            await _emit(io.on_delta, rnd.text)

    async def _run_tools(
        self,
        messages: list[dict[str, Any]],
        rnd: _Round,
        turn: _TurnState,
        io: _TurnIO,
        records: list[dict[str, Any]],
    ) -> None:
        """Execute a completion's tool calls, extending messages and records."""
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": rnd.text or None,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments_json},
                }
                for tc in rnd.tool_calls
            ],
        }
        if rnd.reasoning:
            # Without its earlier reasoning, Qwen4 often stops reasoning and loses its plan.
            assistant["reasoning_content"] = rnd.reasoning
        messages.append(assistant)

        for tc in rnd.tool_calls:
            if turn.cancel_event.is_set():
                return
            await _emit(io.on_tool_call, tc)
            tool_task = asyncio.create_task(self._execute_tool_call(tc, turn))
            turn.active_tool_task = tool_task
            try:
                output = await tool_task
            except asyncio.CancelledError:
                records.append(
                    self._record_tool(
                        tc, "Stopped; it may have partly taken effect.", turn.step, "cancelled"
                    )
                )
                if turn.cancel_event.is_set():
                    return
                raise
            finally:
                if turn.active_tool_task is tool_task:
                    turn.active_tool_task = None
            records.append(self._record_tool(tc, output, turn.step))
            await _emit(io.on_step, step_view(records[-1], tc.id))
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})
            if self._is_live(tc.name):
                live = {
                    call["id"]
                    for message in messages
                    for call in message.get("tool_calls") or []
                    if self._is_live(call["function"]["name"])
                }
                _drop_old_views(messages, live)

    def _is_live(self, name: str) -> bool:
        """Return whether a tool's results show something that keeps changing."""
        return bool(getattr(getattr(self.registry, "tools", {}).get(name), "live_view", False))

    def _record_tool(
        self,
        tc: ToolCallRequest,
        output: str,
        step: StepReport | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Build the short, redacted record of a tool call that later turns will see."""
        step = step or StepReport()
        try:
            args = json.loads(tc.arguments_json or "{}")
        except json.JSONDecodeError:
            args = {}
        if step.changed_args is not None:
            args = step.changed_args
        if not isinstance(args, dict):
            args = {}
        result = output
        guard = getattr(self.registry, "safety_guard", None)
        if guard is not None:
            args = guard.redact_args(args)
            result = guard.redact_text(result)
        record = {
            "name": tc.name,
            "arguments": _shorten(args, _RECORD_ARG_CHARS),
            "status": status or _tool_status(output),
            "result": _shorten(result, _RECORD_RESULT_CHARS),
            # Only for the window.
            "summary": _shorten(step.summary, _RECORD_SUMMARY_CHARS),
            "approval": approval(step.decision),
            "duration_ms": step.duration_ms,
        }
        tool = getattr(self.registry, "tools", {}).get(tc.name)
        if record["status"] == "ok" and not getattr(tool, "keep_result", True):
            record["result"] = NOT_KEPT
            if step.changed_args is not None:
                record["result"] += " The user changed this before approving it, as shown here."
        find_sources = getattr(tool, "sources", None)
        if record["status"] == "ok" and find_sources is not None:
            sources = find_sources(json.loads(output))
            record["sources"] = guard.redact_args(sources) if guard is not None else sources
        return record

    def describe_call(self, tc: ToolCallRequest) -> str:
        """Return what a tool call is about to do, for the window."""
        try:
            args = json.loads(tc.arguments_json or "{}")
        except json.JSONDecodeError:
            args = {}
        describe = getattr(self.registry, "describe_call", None)
        return describe(tc.name, args) if describe and isinstance(args, dict) else tc.name

    async def _execute_tool_call(self, tc: ToolCallRequest, turn: _TurnState) -> str:
        """Execute a tool call through the attached registry if available."""
        turn.step = StepReport()
        current_step.set(turn.step)
        if self.registry is None:
            return json.dumps({"error": "No tool registry configured"})
        try:
            args = json.loads(tc.arguments_json) if tc.arguments_json else {}
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"Invalid tool arguments JSON: {exc}"})
        if not isinstance(args, dict):
            return json.dumps({"error": "Tool arguments must be a JSON object."})

        result = self.registry.execute(
            tc.name, args, session_id=turn.session_id, user_text=turn.user_text
        )
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)
