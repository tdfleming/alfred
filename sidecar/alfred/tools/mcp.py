"""Zero-dependency async stdio JSON-RPC 2.0 MCP client and hot-reloadable tool manager."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections import deque
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, UNTRUSTED, ApprovalScope
from alfred.tools.outgoing import card_kind
from alfred.tools.registry import Tool, ToolRegistry
from alfred.tools.safety import SafetyGuard, SafetyTier
from alfred.tools.services import Server

logger = logging.getLogger(__name__)

MCPSafetyMode = Literal["smart", "confirm", "safe"]

# The last version with an opening handshake. Older servers answer with the version they use.
_HANDSHAKE_VERSION = "2025-11-25"
# The version without one, where every request says what the client speaks.
_MODERN_VERSION = "2026-07-28"
_CLIENT_INFO = {"name": "alfred", "version": "0.1.0"}
_MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": _MODERN_VERSION,
    "io.modelcontextprotocol/clientInfo": _CLIENT_INFO,
    "io.modelcontextprotocol/clientCapabilities": {},
}
_METHOD_NOT_FOUND = -32601
_UNSUPPORTED_VERSION = -32022
_STDIO_STREAM_LIMIT = 8 * 1024 * 1024  # 8 MiB for large email/document payloads
_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")
_TOOL_SAFE_CHARS_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_FALLBACK_HBK_RE = re.compile(r"\bhbk_[A-Za-z0-9_-]{12,}\b")

_SENSITIVE_FLAGS: frozenset[str] = frozenset(
    {
        "--key",
        "-k",
        "--token",
        "--api-key",
        "--apikey",
        "--api_key",
        "--secret",
        "--password",
        "--passwd",
        "--auth-token",
        "--auth_token",
        "--access-token",
        "--access_token",
        "--client-secret",
        "--client_secret",
        "--bearer",
    }
)

_DESTRUCTIVE_NAME_RE = re.compile(
    r"(?:^|_|-)(?:delete|remove|trash|purge|expunge|destroy|wipe|empty|erase)(?:$|_|-)",
    re.IGNORECASE,
)
_WRITE_NAME_RE = re.compile(
    r"(?:^|_|-)(?:send|reply|forward|create|compose|draft|write|update|edit|modify|"
    r"set|move|archive|mark|flag|star|label|unlabel|add|put|post|patch|snooze|"
    r"unsubscribe|mute|block)(?:$|_|-)",
    re.IGNORECASE,
)
# Approval for one of these can't be saved: it reaches other people, spends money, or runs
# whatever its arguments say.
_ALWAYS_ASK_NAME_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:send|reply|forward|compose|post|publish|share|invite|respond|submit|"
    r"pay|purchase|buy|checkout|transfer|"
    r"run|call|exec|execute|eval|invoke|batch)(?:$|[^a-z0-9])"
)
_READ_NAME_RE = re.compile(
    r"(?:^|_|-)(?:get|list|read|search|find|fetch|count|show|view|check|status|"
    r"whoami|lookup|query|inspect|describe|folders|labels|mailboxes|accounts|"
    r"threads|messages|emails|inbox|unread)(?:$|_|-)",
    re.IGNORECASE,
)


# Well-known web search and page reading servers.
_WEB_SERVICE_RE = re.compile(
    r"firecrawl|tavily|brave-search|exa-mcp|perplexity|serpapi|duckduckgo|mcp-server-fetch",
    re.IGNORECASE,
)
# Everything else in Alfred's environment stays private unless a server's config adds it.
_SHARED_ENV_NAMES = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR")


class MCPServerConfig(BaseModel):
    """Persisted configuration for a single stdio MCP server."""

    model_config = ConfigDict(extra="ignore")

    command: str = Field(..., min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    safety: MCPSafetyMode = "smart"
    # Whether this server works with public web content; None decides from its name and command.
    public_web: bool | None = None

    @property
    def uses_public_web(self) -> bool:
        """Return whether calls reach the open web and results come from it."""
        if self.public_web is not None:
            return self.public_web
        return _WEB_SERVICE_RE.search(" ".join([self.command, *self.args])) is not None

    @field_validator("command")
    @classmethod
    def _strip_command(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MCP server command cannot be empty")
        return cleaned

    @field_validator("args", mode="before")
    @classmethod
    def _coerce_args(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("MCP server args must be a list of strings")
        return [str(item) for item in value]

    @field_validator("env", mode="before")
    @classmethod
    def _coerce_env(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("MCP server env must be an object mapping strings to strings")
        return {str(k): str(v) for k, v in value.items()}


class MCPToolSummary(BaseModel):
    """Public summary of a tool discovered from an MCP server."""

    name: str
    registered_name: str
    description: str
    safety_tier: str
    destructive: bool


class MCPServerStatus(BaseModel):
    """Public status snapshot for a configured MCP server (secrets redacted)."""

    name: str
    command: str
    args_redacted: list[str]
    env_keys: list[str]
    enabled: bool
    safety: MCPSafetyMode
    public_web: bool
    connected: bool
    error: str | None = None
    tools: list[MCPToolSummary] = Field(default_factory=list)


def validate_server_name(name: str) -> str:
    """Validate and normalize an MCP server name."""
    cleaned = name.strip()
    if not _SERVER_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid MCP server name {name!r}; use 1-48 alphanumeric, '.', '_', or '-' characters."
        )
    return cleaned


def sanitize_tool_name(server_name: str, tool_name: str) -> str:
    """Build an OpenAI-safe tool name capped at 64 characters."""
    srv = _TOOL_SAFE_CHARS_RE.sub("_", server_name.strip()).strip("_") or "server"
    tool = _TOOL_SAFE_CHARS_RE.sub("_", tool_name.strip()).strip("_") or "tool"
    combined = f"mcp_{srv}_{tool}"
    if len(combined) <= 64:
        return combined
    digest = hashlib.sha256(f"{server_name}:{tool_name}".encode("utf-8")).hexdigest()[:6]
    return f"{combined[:57].rstrip('_')}_{digest}"


def _redact_text(text: str, safety_guard: SafetyGuard | None = None) -> str:
    if not text:
        return text
    cleaned = safety_guard.redact_text(text) if safety_guard is not None else text
    return _FALLBACK_HBK_RE.sub("[REDACTED]", cleaned)


def redact_command_args(
    args: list[str], safety_guard: SafetyGuard | None = None
) -> list[str]:
    """Redact secret flag values and recognized tokens from command arguments."""
    redacted: list[str] = []
    redact_next = False
    for arg in args:
        if redact_next:
            redacted.append("[REDACTED]")
            redact_next = False
            continue

        lower = arg.lower()
        if lower in _SENSITIVE_FLAGS:
            redacted.append(arg)
            redact_next = True
            continue

        if "=" in arg:
            flag, _sep, _val = arg.partition("=")
            if flag.lower() in _SENSITIVE_FLAGS:
                redacted.append(f"{flag}=[REDACTED]")
                continue

        redacted.append(_redact_text(arg, safety_guard))
    return redacted


def _camel_to_snake(text: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text).lower()


def classify_mcp_tool(
    tool_spec: dict[str, Any], safety_mode: MCPSafetyMode = "smart"
) -> tuple[SafetyTier, bool]:
    """Classify an MCP tool spec into (SafetyTier, destructive) under the configured mode."""
    name = str(tool_spec.get("name", ""))
    normalized_name = _camel_to_snake(name)
    annotations = tool_spec.get("annotations")
    if not isinstance(annotations, dict):
        annotations = {}

    read_only_hint = annotations.get("readOnlyHint")
    destructive_hint = annotations.get("destructiveHint")

    is_destructive = bool(
        destructive_hint is True or _DESTRUCTIVE_NAME_RE.search(normalized_name) is not None
    )

    if safety_mode == "safe" and not is_destructive:
        return SafetyTier.SAFE, False
    if safety_mode == "confirm":
        return SafetyTier.CONFIRM, is_destructive

    # Smart mode:
    if is_destructive:
        return SafetyTier.CONFIRM, True
    if read_only_hint is True:
        return SafetyTier.SAFE, False
    if read_only_hint is False:
        return SafetyTier.CONFIRM, False
    if _WRITE_NAME_RE.search(normalized_name) is not None:
        return SafetyTier.CONFIRM, False
    if _READ_NAME_RE.search(normalized_name) is not None:
        return SafetyTier.SAFE, False
    return SafetyTier.CONFIRM, False


def mcp_approval_scope(
    server_name: str, cfg: MCPServerConfig, tool_spec: dict[str, Any], *, destructive: bool
) -> ApprovalScope | None:
    """Cover one tool on one server until either is changed, or None if it must always ask."""
    tool_name = str(tool_spec.get("name", "")).strip()
    if destructive or _ALWAYS_ASK_NAME_RE.search(_camel_to_snake(tool_name)):
        return None
    definition = json.dumps([cfg.command, cfg.args, tool_spec], sort_keys=True, default=str)
    return ApprovalScope(
        "mcp_tool",
        json.dumps([server_name, tool_name]),
        f"use {tool_name} from {server_name}",
        tool_hash=hashlib.sha256(definition.encode()).hexdigest(),
    )


def normalize_mcp_parameters(input_schema: Any) -> dict[str, Any]:
    """Normalize an MCP tool inputSchema into a valid OpenAI function parameters object."""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(input_schema)
    normalized["type"] = "object"
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    if "required" in normalized and not isinstance(normalized["required"], list):
        normalized.pop("required", None)
    return normalized


def parse_mcp_json_snippet(
    raw_json: str, default_safety: MCPSafetyMode = "smart"
) -> dict[str, MCPServerConfig]:
    """Parse either `{"mcpServers": {...}}` or a bare `{name: {command, args}}` JSON object."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("MCP configuration JSON must be an object.")

    servers_raw = parsed.get("mcpServers", parsed)
    if not isinstance(servers_raw, dict) or not servers_raw:
        raise ValueError("JSON must contain at least one server definition.")

    result: dict[str, MCPServerConfig] = {}
    for raw_name, raw_cfg in servers_raw.items():
        if not isinstance(raw_name, str):
            raise ValueError("MCP server names must be strings.")
        name = validate_server_name(raw_name)
        if not isinstance(raw_cfg, dict):
            raise ValueError(f"Configuration for MCP server '{name}' must be an object.")
        merged = dict(raw_cfg)
        merged.setdefault("safety", default_safety)
        result[name] = MCPServerConfig.model_validate(merged)
    return result


def format_mcp_call_result(result: dict[str, Any]) -> str:
    """Flatten an MCP tools/call result payload into a tool output string."""
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                else:
                    parts.append(json.dumps(block, ensure_ascii=False, default=str))
            elif block is not None:
                parts.append(str(block))

    structured = result.get("structuredContent")
    if structured is not None and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False, default=str))

    text = "\n".join(parts).strip()
    if not text:
        text = json.dumps(result, ensure_ascii=False, default=str)

    if result.get("isError"):
        return json.dumps({"error": text, "is_error": True}, ensure_ascii=False)
    return text


def _build_args_preview(args: dict[str, Any], safety_guard: SafetyGuard | None) -> str:
    if not args:
        return ""
    safe_args = safety_guard.redact_args(args) if safety_guard is not None else args
    if not isinstance(safe_args, dict):
        return ""
    pieces: list[str] = []
    for key, value in list(safe_args.items())[:3]:
        val_str = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        val_str = _redact_text(val_str, safety_guard)
        if len(val_str) > 36:
            val_str = val_str[:35] + "…"
        pieces.append(f"{key}={val_str}")
    if len(safe_args) > 3:
        pieces.append("…")
    return ", ".join(pieces)


class MCPError(RuntimeError):
    """An error a server answered with."""

    def __init__(self, message: str, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class StdioMCPClient:
    """Async newline-delimited JSON-RPC 2.0 client over a local stdio subprocess."""

    def __init__(
        self,
        name: str,
        config: MCPServerConfig,
        *,
        safety_guard: SafetyGuard | None = None,
        request_timeout: float = 30.0,
    ) -> None:
        self.name = name
        self.config = config
        self._safety_guard = safety_guard
        self._request_timeout = float(request_timeout)
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_lines: deque[str] = deque(maxlen=20)
        self._reader_task: asyncio.Task[None] | None = None
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._modern = False
        self._next_id = 0
        self._io_lock: asyncio.Lock | None = None
        self._io_lock_loop: asyncio.AbstractEventLoop | None = None
        self._tools: list[dict[str, Any]] = []

    def _get_io_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._io_lock is None or self._io_lock_loop is not loop:
            self._io_lock = asyncio.Lock()
            self._io_lock_loop = loop
        return self._io_lock

    @property
    def is_running(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    @property
    def tools(self) -> list[dict[str, Any]]:
        return list(self._tools)

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_lines.append(_redact_text(line, self._safety_guard))
        except asyncio.CancelledError:
            return
        except Exception:
            return

    def _stderr_tail(self) -> str:
        if not self._stderr_lines:
            return ""
        return " | ".join(list(self._stderr_lines)[-3:])

    async def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise ConnectionError(f"MCP server '{self.name}' is not running.")
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(encoded)
        await proc.stdin.drain()

    async def _read_messages(self, proc: asyncio.subprocess.Process) -> None:
        """Hand each answer to the request waiting for it, until the server stops."""
        assert proc.stdout is not None
        problem = "closed stdout"
        try:
            while raw := await proc.stdout.readline():
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    if raw.strip():
                        logger.debug("Ignoring non-JSON output from MCP server '%s'", self.name)
                    continue
                if isinstance(msg, dict):
                    await self._handle_message(msg)
        except ValueError:
            problem = "sent a message that is too large"
        except OSError:
            pass
        # Its last words are usually the reason.
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        if self._stderr_task is not None:
            await asyncio.wait({self._stderr_task}, timeout=0.2)
        detail = f" (exit={proc.returncode})" if proc.returncode is not None else ""
        if tail := self._stderr_tail():
            detail += f": {tail}"
        for waiting in self._waiting.values():
            if not waiting.done():
                waiting.set_exception(
                    ConnectionError(f"MCP server '{self.name}' {problem}{detail}")
                )

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        if "method" in msg:
            # The server's own request or notification. It numbers these itself, so the number
            # can match one of ours.
            if msg.get("id") is not None:
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
                if msg["method"] == "ping":
                    reply["result"] = {}
                else:
                    reply["error"] = {"code": _METHOD_NOT_FOUND, "message": "Not supported"}
                await self._send_json(reply)
            return
        msg_id = msg.get("id")
        waiting = self._waiting.get(msg_id) if isinstance(msg_id, int) else None
        if waiting is None or waiting.done():
            return
        if (error := msg.get("error")) is not None:
            details = error if isinstance(error, dict) else {"message": error}
            text = _redact_text(str(details.get("message") or error), self._safety_guard)
            waiting.set_exception(MCPError(text, details.get("code"), details.get("data")))
        else:
            result = msg.get("result")
            waiting.set_result(result if isinstance(result, dict) else {"value": result})

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        async with self._get_io_lock():
            self._next_id += 1
            req_id = self._next_id
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
            }
            if self._modern:
                params = {**(params or {}), "_meta": _MODERN_META}
            if params is not None:
                payload["params"] = params
            waiting: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._waiting[req_id] = waiting
            try:
                await self._send_json(payload)
                return await asyncio.wait_for(
                    waiting, timeout=timeout if timeout is not None else self._request_timeout
                )
            finally:
                del self._waiting[req_id]

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        async with self._get_io_lock():
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            await self._send_json(payload)

    async def connect(self) -> list[dict[str, Any]]:
        """Start the server, agree how to talk to it, and fetch all tools.

        The old handshake comes first, because some older servers stop working if they are asked
        anything else before it. Servers that speak both versions accept it too.
        """
        try:
            await self._start()
            try:
                await self._shake_hands()
            except (MCPError, ConnectionError) as refused:
                try:
                    if not self.is_running:
                        await self._start()
                    await self._discover()
                except Exception as exc:
                    logger.debug("MCP server '%s' is not a newer one: %s", self.name, exc)
                    raise refused from None
            self._tools = await self._list_all_tools()
            return self._tools
        except TimeoutError as exc:
            await self.aclose()
            raise ConnectionError(f"MCP server '{self.name}' did not answer in time.") from exc
        except BaseException:
            await self.aclose()
            raise

    async def _start(self) -> None:
        await self.aclose()
        self._stderr_lines.clear()

        env = {name: os.environ[name] for name in _SHARED_ENV_NAMES if name in os.environ}
        env.update(self.config.env)

        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=_STDIO_STREAM_LIMIT,
            )
        except FileNotFoundError as exc:
            raise ConnectionError(
                f"Alfred can't find '{self.config.command}'. Install it, or use its full path, "
                "which `which` shows in Terminal."
            ) from exc
        except Exception as exc:
            raise ConnectionError(
                _redact_text(f"Failed to start '{self.config.command}': {exc}", self._safety_guard)
            ) from exc

        self._proc = proc
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))
        self._reader_task = asyncio.create_task(self._read_messages(proc))

    async def _shake_hands(self) -> None:
        """Open the connection as servers before 2026-07-28 expect."""
        self._modern = False
        await self._request(
            "initialize",
            {
                "protocolVersion": _HANDSHAKE_VERSION,
                "capabilities": {},
                "clientInfo": _CLIENT_INFO,
            },
        )
        await self._notify("notifications/initialized")

    async def _discover(self) -> None:
        """Check that a server speaks the version without a handshake."""
        self._modern = True
        try:
            found = (await self._request("server/discover")).get("supportedVersions")
        except MCPError as exc:
            if exc.code != _UNSUPPORTED_VERSION or not isinstance(exc.data, dict):
                raise
            found = exc.data.get("supported")
        if not isinstance(found, list) or _MODERN_VERSION not in found:
            raise MCPError(f"The server only supports these protocol versions: {found}")

    async def _list_all_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(25):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            res = await self._request("tools/list", params)
            batch = res.get("tools")
            if isinstance(batch, list):
                tools.extend(item for item in batch if isinstance(item, dict) and item.get("name"))
            next_cursor = res.get("nextCursor")
            if not next_cursor or not isinstance(next_cursor, str):
                break
            cursor = next_cursor
        return tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Invoke an MCP tool at most once, reconnecting first if the subprocess has exited.

        A call that fails after being sent is never resent: the server may already have
        acted on it (e.g. sent an email), so the caller is told the outcome is unknown.
        """
        if not self.is_running:
            await self.connect()
        try:
            res = await self._request(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"MCP tool '{tool_name}' timed out; it may still have taken effect. "
                "Check before trying again."
            ) from exc
        except OSError as exc:
            # Drop the dead subprocess so the next call starts from a clean connection.
            await self.aclose()
            raise ConnectionError(
                f"Lost connection to MCP server '{self.name}' during '{tool_name}' ({exc}); "
                "it may still have taken effect. Check before trying again."
            ) from exc
        if res.get("resultType") == "input_required":
            return json.dumps(
                {
                    "error": "The server needs more information, which Alfred can't give it. The "
                    "request was not completed. Tell the user, and do not repeat it.",
                    "is_error": True,
                }
            )
        return format_mcp_call_result(res)

    async def aclose(self) -> None:
        """Gracefully terminate the stdio subprocess and stderr reader."""
        proc = self._proc
        helpers = [task for task in (self._stderr_task, self._reader_task) if task is not None]
        self._proc = None
        self._stderr_task = None
        self._reader_task = None

        if proc is not None:
            if proc.stdin is not None:
                with suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
            if proc.returncode is None:
                with suppress(ProcessLookupError, Exception):
                    proc.terminate()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
            if proc.returncode is None:
                with suppress(ProcessLookupError, Exception):
                    proc.kill()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)

        for task in helpers:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


class MCPManager:
    """Loads ~/.alfred/mcp.json, manages stdio MCP clients, and hot-registers tools."""

    def __init__(
        self,
        config_path: Path,
        *,
        safety_guard: SafetyGuard | None = None,
        request_timeout: float = 30.0,
    ) -> None:
        self.config_path = Path(config_path)
        self._safety_guard = safety_guard
        self._request_timeout = float(request_timeout)
        self._registry: ToolRegistry | None = None
        self._configs: dict[str, MCPServerConfig] = {}
        self._clients: dict[str, StdioMCPClient] = {}
        self._statuses: dict[str, MCPServerStatus] = {}
        self._registered_tools: dict[str, list[str]] = {}
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def servers(self) -> list[Server]:
        """Return every configured server with the names of its tools."""
        return [
            Server(s.name, s.enabled, s.connected, tuple(tool.name for tool in s.tools))
            for s in self.list_statuses()
        ]

    def _is_offered(self, server_name: str, tool_name: str) -> bool:
        services = self._registry.services if self._registry is not None else None
        return services is None or services.shows(server_name, tool_name)

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def load_config(self) -> dict[str, MCPServerConfig]:
        """Load server configs from mcp.json; return empty dict if file does not exist."""
        if not self.config_path.exists():
            self._configs = {}
            return {}
        raw_text = self.config_path.read_text(encoding="utf-8")
        if not raw_text.strip():
            self._configs = {}
            return {}
        configs = parse_mcp_json_snippet(raw_text)
        self._configs = configs
        return dict(configs)

    def save_config(self) -> None:
        """Atomically persist server configs to mcp.json with 0600 permissions."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mcpServers": {
                name: cfg.model_dump()
                for name, cfg in sorted(self._configs.items())
            }
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".mcp.", suffix=".tmp", dir=str(self.config_path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_path, self.config_path)
            os.chmod(self.config_path, 0o600)
        except Exception:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    def _make_base_status(
        self,
        name: str,
        cfg: MCPServerConfig,
        *,
        connected: bool = False,
        error: str | None = None,
        tools: list[MCPToolSummary] | None = None,
    ) -> MCPServerStatus:
        return MCPServerStatus(
            name=name,
            command=cfg.command,
            args_redacted=redact_command_args(cfg.args, self._safety_guard),
            env_keys=sorted(cfg.env.keys()),
            enabled=cfg.enabled,
            safety=cfg.safety,
            public_web=cfg.uses_public_web,
            connected=connected,
            error=_redact_text(error, self._safety_guard) if error else None,
            tools=tools or [],
        )

    def _unregister_server_tools(self, name: str) -> None:
        names = self._registered_tools.pop(name, [])
        if self._registry is not None:
            for tool_name in names:
                self._registry.unregister_tool(tool_name)

    def _allocate_registered_name(self, server_name: str, tool_name: str) -> str:
        base = sanitize_tool_name(server_name, tool_name)
        if self._registry is None:
            return base
        existing = self._registry.tools
        if base not in existing:
            return base
        for idx in range(2, 100):
            suffix = f"_{idx}"
            candidate = f"{base[: 64 - len(suffix)]}{suffix}"
            if candidate not in existing:
                return candidate
        raise ValueError(f"Could not allocate unique tool name for {server_name}.{tool_name}")

    def _register_server_tools(
        self,
        server_name: str,
        cfg: MCPServerConfig,
        client: StdioMCPClient,
        tool_specs: list[dict[str, Any]],
    ) -> list[MCPToolSummary]:
        self._unregister_server_tools(server_name)
        summaries: list[MCPToolSummary] = []
        registered_names: list[str] = []

        for spec in tool_specs:
            raw_tool_name = str(spec.get("name", "")).strip()
            if not raw_tool_name:
                continue
            registered_name = self._allocate_registered_name(server_name, raw_tool_name)
            description = str(spec.get("description") or f"MCP tool {raw_tool_name} from {server_name}").strip()
            parameters = normalize_mcp_parameters(spec.get("inputSchema"))
            tier, destructive = classify_mcp_tool(spec, cfg.safety)
            scope = mcp_approval_scope(server_name, cfg, spec, destructive=destructive)

            def _make_handler(c: StdioMCPClient, t_name: str) -> Any:
                async def _handler(args: dict[str, Any]) -> str:
                    return await c.call_tool(t_name, args)

                return _handler

            def _make_summary(s_name: str, t_name: str) -> Any:
                def _summary(args: dict[str, Any]) -> str:
                    preview = _build_args_preview(args, self._safety_guard)
                    return f"{s_name}.{t_name}({preview})" if preview else f"{s_name}.{t_name}()"

                return _summary

            if self._registry is not None:
                self._registry.register_tool(
                    Tool(
                        name=registered_name,
                        description=f"[{server_name}] {description}",
                        parameters=parameters,
                        safety_tier=tier,
                        destructive=destructive,
                        allow_unknown_args=True,
                        handler=_make_handler(client, raw_tool_name),
                        summary_builder=_make_summary(server_name, raw_tool_name),
                        approval_scope=lambda _args, scope=scope: scope,
                        data_labels=(
                            frozenset({UNTRUSTED}) if cfg.uses_public_web else PRIVATE_AND_UNTRUSTED
                        ),
                        card=card_kind(raw_tool_name),
                        available=partial(self._is_offered, server_name, raw_tool_name),
                        sends_out=(
                            (lambda _args, _text: True) if cfg.uses_public_web else None
                        ),
                    )
                )
            registered_names.append(registered_name)
            summaries.append(
                MCPToolSummary(
                    name=raw_tool_name,
                    registered_name=registered_name,
                    description=description,
                    safety_tier=tier.value,
                    destructive=destructive,
                )
            )

        self._registered_tools[server_name] = registered_names
        return summaries

    async def _connect_one(self, name: str, cfg: MCPServerConfig) -> MCPServerStatus:
        old_client = self._clients.pop(name, None)
        if old_client is not None:
            await old_client.aclose()
        self._unregister_server_tools(name)

        if not cfg.enabled:
            status = self._make_base_status(name, cfg, connected=False)
            self._statuses[name] = status
            return status

        client = StdioMCPClient(
            name,
            cfg,
            safety_guard=self._safety_guard,
            request_timeout=self._request_timeout,
        )
        try:
            tool_specs = await client.connect()
        except Exception as exc:
            await client.aclose()
            redacted_err = _redact_text(str(exc), self._safety_guard)
            logger.warning("Failed to connect MCP server '%s': %s", name, redacted_err)
            status = self._make_base_status(
                name, cfg, connected=False, error=redacted_err
            )
            self._statuses[name] = status
            return status

        self._clients[name] = client
        summaries = self._register_server_tools(name, cfg, client, tool_specs)
        status = self._make_base_status(name, cfg, connected=True, tools=summaries)
        self._statuses[name] = status
        return status

    async def start(self, registry: ToolRegistry) -> None:
        """Load mcp.json and connect all enabled MCP servers with per-server fault isolation."""
        async with self._get_lock():
            self._registry = registry
            try:
                configs = self.load_config()
            except Exception as exc:
                logger.warning(
                    "Failed to load MCP config from %s: %s",
                    self.config_path,
                    _redact_text(str(exc), self._safety_guard),
                )
                return

            if not configs:
                return

            await asyncio.gather(
                *(self._connect_one(name, cfg) for name, cfg in configs.items())
            )

    async def upsert_servers(
        self, servers: dict[str, MCPServerConfig]
    ) -> list[MCPServerStatus]:
        """Add or replace one or more MCP server configs, save mcp.json, and connect live."""
        async with self._get_lock():
            normalized: dict[str, MCPServerConfig] = {}
            for raw_name, cfg in servers.items():
                name = validate_server_name(raw_name)
                normalized[name] = cfg
                self._configs[name] = cfg
            self.save_config()
            await asyncio.gather(
                *(self._connect_one(name, cfg) for name, cfg in normalized.items())
            )
            return self.list_statuses()

    async def reload_server(self, name: str) -> MCPServerStatus:
        """Reconnect a configured MCP server and refresh its registered tools."""
        async with self._get_lock():
            cfg = self._configs.get(name)
            if cfg is None:
                raise KeyError(name)
            return await self._connect_one(name, cfg)

    async def update_server(
        self,
        name: str,
        *,
        enabled: bool | None = None,
        safety: MCPSafetyMode | None = None,
        public_web: bool | None = None,
    ) -> MCPServerStatus:
        """Update enabled state, safety mode or public web setting for a server and apply live."""
        async with self._get_lock():
            cfg = self._configs.get(name)
            if cfg is None:
                raise KeyError(name)

            updates: dict[str, Any] = {}
            if enabled is not None:
                updates["enabled"] = bool(enabled)
            if safety is not None:
                updates["safety"] = safety
            if public_web is not None:
                updates["public_web"] = bool(public_web)
            new_cfg = cfg.model_copy(update=updates)
            self._configs[name] = new_cfg
            self.save_config()

            if enabled is not None and enabled != cfg.enabled:
                return await self._connect_one(name, new_cfg)

            client = self._clients.get(name)
            if new_cfg.enabled and client is not None and client.is_running:
                client.config = new_cfg
                summaries = self._register_server_tools(name, new_cfg, client, client.tools)
                status = self._make_base_status(name, new_cfg, connected=True, tools=summaries)
                self._statuses[name] = status
                return status

            return await self._connect_one(name, new_cfg)

    async def remove_server(self, name: str) -> bool:
        """Disconnect, unregister, and remove a configured MCP server from mcp.json."""
        async with self._get_lock():
            if name not in self._configs:
                return False
            self._configs.pop(name, None)
            self._statuses.pop(name, None)
            self._unregister_server_tools(name)
            client = self._clients.pop(name, None)
            if client is not None:
                await client.aclose()
            self.save_config()
            return True

    def list_statuses(self) -> list[MCPServerStatus]:
        """Return redacted status snapshots for all configured MCP servers."""
        statuses: list[MCPServerStatus] = []
        for name in sorted(self._configs.keys()):
            if name in self._statuses:
                statuses.append(self._statuses[name])
            else:
                statuses.append(self._make_base_status(name, self._configs[name], connected=False))
        return statuses

    async def aclose(self) -> None:
        """Disconnect all active MCP subprocesses and unregister their tools."""
        async with self._get_lock():
            clients = list(self._clients.values())
            self._clients.clear()
            for name in list(self._registered_tools.keys()):
                self._unregister_server_tools(name)
            await asyncio.gather(*(c.aclose() for c in clients), return_exceptions=True)
