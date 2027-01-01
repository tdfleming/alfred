"""Running one coding agent, and reporting each step it takes.

Claude Code prints its steps with `--output-format stream-json`. Antigravity is driven over the
Agent Client Protocol, which also carries its requests for permission.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from alfred.tools.coding_requests import AgentAnswer, AgentRequest, Ask, from_form, permission, to_form

OnStep = Callable[[str], None]
STREAM_LIMIT = 8 * 1024 * 1024
_MAX_STEP_CHARS = 160
_MAX_KEPT_CHARS = 2_000_000
_CANCEL_SECONDS = 2.0
# How often Antigravity is told to carry on, since it ends its turn when refused.
_MAX_CARRY_ONS = 5
_CARRY_ON = (
    "{reason} Carry on without it and don't work around it. If nothing else is left to do, say in "
    "a few sentences what you did and what you could not do."
)


@dataclass
class AgentResult:
    """How an agent's turn ended."""

    status: Literal["completed", "failed", "cancelled"]
    answer: str = ""
    error: str = ""
    session_id: str | None = None


def one_line(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= _MAX_STEP_CHARS else f"{line[: _MAX_STEP_CHARS - 1]}…"


def _short_path(path: str, cwd: str) -> str:
    """Name a file by its place in the project, if it is in it."""
    full = Path(os.path.realpath(os.path.join(cwd, path)))
    with suppress(ValueError):
        return str(full.relative_to(os.path.realpath(cwd)))
    return str(path)


async def drain(stream: asyncio.StreamReader, keep: int = 20_000) -> str:
    """Read a stream to its end and return the last part."""
    tail = b""
    while chunk := await stream.read(65_536):
        tail = (tail + chunk)[-keep:]
    return tail.decode("utf-8", errors="replace")


async def _lines(stream: asyncio.StreamReader) -> Any:
    while True:
        try:
            line = await stream.readline()
        except ValueError:
            continue  # Longer than the limit. Only that line is lost.
        if not line:
            return
        yield line.decode("utf-8", errors="replace")


async def _descendants(pid: int) -> list[int]:
    """List every process started by this one, however deep."""
    process = await asyncio.create_subprocess_exec(
        "/bin/ps", "-axo", "pid=,ppid=", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    output, _ = await process.communicate()
    children: dict[int, list[int]] = {}
    for row in output.decode().splitlines():
        child, parent = row.split()
        children.setdefault(int(parent), []).append(int(child))
    found: list[int] = []
    waiting = [pid]
    while waiting:
        new = children.get(waiting.pop(), [])
        found += new
        waiting += new
    return found


async def stop_process(process: asyncio.subprocess.Process, grace: float = 3.0) -> None:
    """Stop a process with everything it started, including what left its process group."""
    if process.returncode is None:
        started = await _descendants(process.pid)
    else:
        started = []

    def send(number: signal.Signals) -> None:
        # Started with start_new_session=True, so the group has the leader's number.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)
        for pid in started:
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, number)

    send(signal.SIGTERM)
    with suppress(TimeoutError):
        async with asyncio.timeout(grace):
            await process.wait()
    # Always, because a child can outlive a leader that stopped when asked.
    send(signal.SIGKILL)
    with suppress(TimeoutError):
        async with asyncio.timeout(2.0):
            await process.wait()


def describe_claude_event(event: dict[str, Any], cwd: str, commands: dict[str, str]) -> list[str]:
    """Return the steps in one line of Claude Code's output. Remembers commands by their number."""
    if event.get("type") == "system" and event.get("subtype") == "permission_denied":
        what = commands.get(str(event.get("tool_use_id"))) or event.get("tool_name") or "a tool"
        return [one_line(f"Not allowed: {what}")]
    if event.get("type") != "assistant":
        return []
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    steps = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = str(block.get("name") or "")
        given = block.get("input") if isinstance(block.get("input"), dict) else {}
        path = str(given.get("file_path") or given.get("notebook_path") or "")
        if name in {"Edit", "MultiEdit", "Write", "NotebookEdit"} and path:
            steps.append(f"Editing {_short_path(path, cwd)}")
        elif name == "Read" and path:
            steps.append(f"Reading {_short_path(path, cwd)}")
        elif name == "Bash":
            commands[str(block.get("id"))] = str(given.get("command") or "")
            steps.append(f"Running: {given.get('command') or ''}")
        elif name in {"Grep", "Glob"}:
            steps.append(f"Searching for {given.get('pattern') or 'files'}")
        elif name:
            steps.append(f"Using {name}")
    return [one_line(step) for step in steps]


async def run_printing_agent(
    process: asyncio.subprocess.Process,
    *,
    cwd: str,
    on_step: OnStep,
    parse: Callable[[str], tuple[str, str | None]],
) -> AgentResult:
    """Follow an agent that prints its result, with or without its steps."""
    assert process.stdout is not None and process.stderr is not None
    errors = asyncio.create_task(drain(process.stderr))
    try:
        final: dict[str, Any] | None = None
        session_id: str | None = None
        other: list[str] = []
        size = 0
        commands: dict[str, str] = {}
        async for line in _lines(process.stdout):
            event: Any = None
            if line.startswith("{"):
                with suppress(ValueError):
                    event = json.loads(line)
            if not isinstance(event, dict) or "type" not in event:
                if size < _MAX_KEPT_CHARS:
                    other.append(line)
                    size += len(line)
                continue
            if isinstance(event.get("session_id"), str):
                session_id = event["session_id"]
            if event["type"] == "result":
                final = event
            for step in describe_claude_event(event, cwd, commands):
                on_step(step)
        code = await process.wait()
        said = (await errors).strip()
    finally:
        errors.cancel()
    if final is not None:
        answer = str(final.get("result") or "")
        failed = bool(final.get("is_error"))
    else:
        answer, found = parse("".join(other))
        session_id = session_id or found
        failed = False
    if code != 0 or failed:
        reason = said or (answer if failed else "") or f"It stopped with code {code}."
        return AgentResult("failed", answer, reason, session_id)
    return AgentResult("completed", answer, "", session_id)


class ProtocolError(Exception):
    """Antigravity refused a request or stopped answering."""


@dataclass
class AcpAgent:
    """One conversation with an agent over the Agent Client Protocol."""

    process: asyncio.subprocess.Process
    cwd: str
    on_step: OnStep
    ask: Ask
    session_id: str | None = None
    _next: int = 0
    _waiting: dict[int, asyncio.Future[Any]] = field(default_factory=dict)
    _listening: bool = False
    _cancelled: bool = False
    _message: str = ""
    _message_id: Any = None
    _refused: str = ""
    _answering: set[asyncio.Task[None]] = field(default_factory=set)

    async def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        try:
            self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ProtocolError("It stopped unexpectedly.") from exc

    async def _ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next += 1
        number = self._next
        answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[number] = answer
        await self._send({"id": number, "method": method, "params": params})
        result = await answer
        return result if isinstance(result, dict) else {}

    def _inside(self, path: Any) -> bool:
        if not isinstance(path, str):
            return False
        return Path(os.path.realpath(os.path.join(self.cwd, path))).is_relative_to(
            os.path.realpath(self.cwd)
        )

    def _edits_project(self, call: dict[str, Any]) -> bool:
        places = call.get("locations")
        return call.get("kind") == "edit" and isinstance(places, list) and bool(places) and all(
            isinstance(place, dict) and self._inside(place.get("path")) for place in places
        )

    def _describe(self, call: dict[str, Any]) -> AgentRequest:
        given = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        title = str(call.get("title") or "a tool")
        command = given.get("CommandLine")
        if call.get("kind") == "execute" and isinstance(command, str):
            folder = str(given.get("Cwd") or given.get("cwd") or self.cwd)
            return permission(
                "Run this command?", command, folder=folder, command=command,
                reason=str(given.get("toolSummary") or ""),
            )
        detail = json.dumps(given, ensure_ascii=False, indent=2) if given else title
        return permission(f"Allow: {title}"[:500], detail, folder=self.cwd)

    async def _answer(self, message: dict[str, Any]) -> None:
        """Answer something the agent asked of Alfred."""
        params = message.get("params") or {}
        answer = AgentAnswer()
        if message["method"] == "elicitation/create" and params.get("mode", "form") == "form":
            if not self._cancelled:
                answer = await self.ask(from_form(params))
            result = {"action": "cancel"} if self._cancelled else to_form(params, answer)
            await self._send({"id": message["id"], "result": result})
            return
        if message["method"] != "session/request_permission":
            error = {"code": -32601, "message": "Not supported."}
            await self._send({"id": message["id"], "error": error})
            return
        call = params.get("toolCall") or {}
        if self._edits_project(call):
            answer = AgentAnswer(allowed=True)
        elif not self._cancelled:
            answer = await self.ask(self._describe(call))
        allow = answer.allowed
        wanted = "allow_once" if allow else "reject_once"
        option = next((o for o in params.get("options") or () if o.get("kind") == wanted), None)
        if self._cancelled or option is None:
            outcome = {"outcome": "cancelled"}
        else:
            outcome = {"outcome": "selected", "optionId": option.get("optionId")}
        if not allow and not self._cancelled:
            self._refused = answer.reason
        await self._send({"id": message["id"], "result": {"outcome": outcome}})

    def _update(self, update: dict[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            # A new message replaces the last, so that what is left is the final one.
            if update.get("messageId") != self._message_id:
                self._message_id, self._message = update.get("messageId"), ""
            self._message = (self._message + str(content.get("text") or ""))[:_MAX_KEPT_CHARS]
            self._refused = ""
        elif kind == "tool_call":
            title = str(update.get("title") or "a tool")
            places = update.get("locations") or [{}]
            path = str(places[0].get("path") or "")
            name = _short_path(path, self.cwd) if path else title
            words = {"edit": f"Editing {name}", "read": f"Reading {name}", "execute": f"Running: {title}",
                     "delete": f"Deleting {name}", "search": f"Searching: {title}"}
            self.on_step(one_line(words.get(str(update.get("kind")), title)))

    async def _listen(self) -> None:
        assert self.process.stdout is not None
        try:
            async for line in _lines(self.process.stdout):
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    # Separately, so that cancelling still gets through while the user decides.
                    task = asyncio.create_task(self._answer(message))
                    self._answering.add(task)
                    task.add_done_callback(self._answered)
                elif message.get("method") == "session/update":
                    # Loading an old conversation replays it, which isn't progress.
                    if self._listening:
                        self._update((message.get("params") or {}).get("update") or {})
                elif (answer := self._waiting.pop(message.get("id"), None)) and not answer.done():
                    if error := message.get("error"):
                        answer.set_exception(ProtocolError(str(error.get("message") or error)))
                    else:
                        answer.set_result(message.get("result"))
        finally:
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(ProtocolError("It stopped unexpectedly."))

    def _answered(self, task: asyncio.Task[None]) -> None:
        self._answering.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(ProtocolError(str(error)))

    async def cancel(self) -> None:
        """Ask the agent to stop, which also stops commands it is running."""
        self._cancelled = True
        if self.session_id is None or self.process.returncode is not None:
            return
        with suppress(ProtocolError, TimeoutError):
            await self._send({"method": "session/cancel", "params": {"sessionId": self.session_id}})
            async with asyncio.timeout(_CANCEL_SECONDS):
                while self._waiting:
                    await asyncio.sleep(0.02)

    async def _converse(self, prompt: str) -> AgentResult:
        await self._ask("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
                "elicitation": {"form": {}},
            },
            "clientInfo": {"name": "alfred", "version": "1"},
        })
        place = {"cwd": self.cwd, "mcpServers": []}
        if self.session_id is None:
            self.session_id = str((await self._ask("session/new", place)).get("sessionId") or "") or None
            if self.session_id is None:
                raise ProtocolError("It did not start a conversation.")
        else:
            await self._ask("session/load", {"sessionId": self.session_id, **place})
        await self._ask("session/set_mode", {"sessionId": self.session_id, "modeId": "accept-edits"})
        self._listening = True
        reason = ""
        for _ in range(1 + _MAX_CARRY_ONS):
            self._refused, self._message, self._message_id = "", "", None
            ended = await self._ask("session/prompt", {
                "sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}],
            })
            reason = str(ended.get("stopReason") or "")
            if reason != "end_turn" or not self._refused or self._cancelled:
                break
            prompt = _CARRY_ON.format(reason=self._refused)
        if self._cancelled or reason == "cancelled":
            return AgentResult("cancelled", self._message, "", self.session_id)
        if reason != "end_turn":
            return AgentResult("failed", self._message, f"It stopped early: {reason}.", self.session_id)
        return AgentResult("completed", self._message, "", self.session_id)

    async def run(self, prompt: str) -> AgentResult:
        """Give the agent a task and return how it ended."""
        assert self.process.stderr is not None
        errors = asyncio.create_task(drain(self.process.stderr))
        listener = asyncio.create_task(self._listen())
        try:
            return await self._converse(prompt)
        except ProtocolError as exc:
            said = ""
            with suppress(TimeoutError):
                async with asyncio.timeout(0.5):
                    said = (await asyncio.shield(errors)).strip()
            status: Literal["failed", "cancelled"] = "cancelled" if self._cancelled else "failed"
            return AgentResult(status, self._message, said or str(exc), self.session_id)
        finally:
            left = [listener, errors, *self._answering]
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
