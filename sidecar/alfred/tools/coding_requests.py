"""What a coding agent can ask of the user, and how the answer is given back to it."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from alfred.tools.outgoing import HIDDEN_RE

# Sending a very large input back can make Claude Code reject the answer.
_MAX_ECHO_CHARS = 30_000
_MAX_REQUEST_BYTES = 8 * 1024 * 1024


class Choice(BaseModel):
    """One answer the agent offers."""

    value: str
    label: str
    description: str = ""


class Question(BaseModel):
    """One thing the agent wants to know."""

    key: str
    text: str
    choices: list[Choice] = Field(default_factory=list)
    several: bool = False
    # Whether the user can type an answer of their own.
    free: bool = True


class AgentRequest(BaseModel):
    """Something only the user can answer, shown with the job while it waits."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    kind: Literal["permission", "question"]
    title: str
    # Exactly what would be done, such as a whole command.
    detail: str = ""
    folder: str = ""
    # What the agent says it is for.
    reason: str = ""
    warnings: list[str] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    expires_at: float = 0.0
    # The command to check against the blocked list, if it is one.
    command: str | None = None


class AgentAnswer(BaseModel):
    """The user's decision. Without permission or answers, `reason` says why."""

    allowed: bool = False
    answers: dict[str, list[str]] = Field(default_factory=dict)
    reason: str = "The user said no."


Ask = Callable[[AgentRequest], Awaitable[AgentAnswer]]


def permission(
    title: str, detail: str, *, folder: str, reason: str = "", command: str | None = None
) -> AgentRequest:
    """Describe an action, pointing out text that isn't what it seems."""
    warnings = []
    if HIDDEN_RE.search(detail):
        warnings.append("This contains hidden characters, so it may not read the way it looks.")
    return AgentRequest(
        kind="permission", title=title, detail=detail, folder=folder, reason=reason[:500],
        warnings=warnings, command=command,
    )


def _pretty(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def from_claude(tool: str, given: dict[str, Any], cwd: str) -> AgentRequest:
    """Describe what Claude Code sends to its permission tool."""
    if tool == "AskUserQuestion":
        questions = []
        for item in given.get("questions") or ():
            text = str(item.get("question") or "")
            choices = [
                Choice(value=str(o.get("label")), label=str(o.get("label")), description=str(o.get("description") or ""))
                for o in item.get("options") or ()
            ]
            questions.append(
                Question(key=text, text=text, choices=choices, several=bool(item.get("multiSelect")))
            )
        return AgentRequest(kind="question", title="claude has a question", questions=questions)
    if tool == "Bash" and isinstance(given.get("command"), str):
        # Anything unusual about how it would run is shown too.
        other = {k: v for k, v in given.items() if k not in {"command", "description", "timeout"}}
        detail = given["command"] + (f"\n\n{_pretty(other)}" if other else "")
        return permission(
            "Run this command?", detail, folder=cwd, reason=str(given.get("description") or ""),
            command=given["command"],
        )
    path = given.get("file_path") or given.get("notebook_path")
    title = f"Change {path}?" if path and tool != "Read" else f"Use {tool}?"
    return permission(title, _pretty(given), folder=cwd)


def to_claude(tool: str, given: dict[str, Any], answer: AgentAnswer) -> dict[str, Any]:
    """Say the user's decision the way Claude Code expects it."""
    if not answer.allowed:
        return {"behavior": "deny", "message": answer.reason}
    if tool == "AskUserQuestion":
        several = {q.get("question"): bool(q.get("multiSelect")) for q in given.get("questions") or ()}
        answers = {
            key: values if several.get(key) else ", ".join(values)
            for key, values in answer.answers.items()
        }
        return {"behavior": "allow", "updatedInput": {**given, "answers": answers}}
    if len(json.dumps(given)) > _MAX_ECHO_CHARS:
        return {"behavior": "allow"}
    return {"behavior": "allow", "updatedInput": given}


def _choices(schema: dict[str, Any]) -> list[Choice]:
    found = schema.get("oneOf") or schema.get("anyOf")
    if isinstance(found, list):
        return [
            Choice(value=str(o["const"]), label=str(o.get("title") or o["const"]), description=str(o.get("description") or ""))
            for o in found if isinstance(o, dict) and "const" in o
        ]
    values = schema.get("enum")
    names = schema.get("enumNames") or values
    return [Choice(value=str(v), label=str(n)) for v, n in zip(values, names)] if isinstance(values, list) else []


def from_form(params: dict[str, Any]) -> AgentRequest:
    """Describe a form sent over the Agent Client Protocol."""
    fields: dict[str, Any] = (params.get("requestedSchema") or {}).get("properties") or {}
    questions = []
    for key, schema in fields.items():
        if key.endswith("_other") and key.removesuffix("_other") in fields:
            continue  # Room to type an answer to the one before.
        several = schema.get("type") == "array"
        choices = _choices(schema.get("items") or {} if several else schema)
        if schema.get("type") == "boolean":
            choices = [Choice(value="true", label="Yes"), Choice(value="false", label="No")]
        text = str(schema.get("title") or key)
        if schema.get("description"):
            text += f"\n{schema['description']}"
        questions.append(
            Question(key=key, text=text, choices=choices, several=several,
                     free=not choices or f"{key}_other" in fields)
        )
    title = str(params.get("message") or "agy has a question")
    return AgentRequest(kind="question", title=title[:500], questions=questions)


def to_form(params: dict[str, Any], answer: AgentAnswer) -> dict[str, Any]:
    """Fill in a form with the user's answers."""
    if not answer.allowed:
        return {"action": "decline"}
    fields: dict[str, Any] = (params.get("requestedSchema") or {}).get("properties") or {}
    content: dict[str, Any] = {}
    for question in from_form(params).questions:
        values = answer.answers.get(question.key, [])
        offered = {choice.value for choice in question.choices}
        typed = [value for value in values if value not in offered]
        picked = [value for value in values if value in offered]
        if not question.choices:
            picked, typed = typed, []
        kind = fields[question.key].get("type")
        if question.several:
            if picked:
                content[question.key] = picked
        elif picked:
            value: Any = picked[0]
            with suppress(ValueError):
                value = {"boolean": lambda v: v == "true", "integer": int, "number": float}.get(
                    str(kind), str)(value)
            content[question.key] = value
        if typed and f"{question.key}_other" in fields:
            content[f"{question.key}_other"] = ", ".join(typed)
    return {"action": "accept", "content": content}


class ClaudeDesk:
    """Receives Claude Code's requests for one job, over a socket only this user can open."""

    def __init__(self, ask: Ask, cwd: str) -> None:
        self._ask = ask
        self._cwd = cwd
        self._folder = ""
        self._server: asyncio.Server | None = None
        self._busy: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> ClaudeDesk:
        # Short, because macOS limits how long a socket's path can be. Only this user can enter it.
        self._folder = await asyncio.to_thread(tempfile.mkdtemp, prefix="alfred-", dir="/tmp")
        self._server = await asyncio.start_unix_server(
            self._receive, path=os.path.join(self._folder, "ask"), limit=_MAX_REQUEST_BYTES
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._busy):
            task.cancel()
        await asyncio.gather(*self._busy, return_exceptions=True)
        await asyncio.to_thread(shutil.rmtree, self._folder, ignore_errors=True)

    def options(self) -> list[str]:
        """Return the options that make Claude Code ask here."""
        script = str(Path(__file__).with_name("ask_bridge.py"))
        command = {"command": sys.executable, "args": ["-I", script, os.path.join(self._folder, "ask")]}
        return [
            "--mcp-config", json.dumps({"mcpServers": {"alfred_ask": command}}),
            "--permission-prompt-tool", "mcp__alfred_ask__ask",
        ]

    async def _receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._busy.add(task)
        try:
            message = json.loads(await reader.readline())
            tool, given = str(message["tool_name"]), message.get("input") or {}
            answer = await self._ask(from_claude(tool, given, self._cwd))
            writer.write(json.dumps(to_claude(tool, given, answer)).encode() + b"\n")
            await writer.drain()
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            pass  # Closing without an answer is a refusal.
        finally:
            self._busy.discard(task)
            writer.close()
