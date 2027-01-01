"""Talking to MCP servers that speak the old protocol, the new one, or both."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from alfred.tools.mcp import MCPServerConfig, StdioMCPClient

# Plays one kind of server, and writes what it receives to a file.
_SERVER = '''
import json, sys
kind, log = sys.argv[1:]
MODERN = "2026-07-28"
received = []
def send(**message): print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    with open(log, "a") as handle: handle.write(line)
    method, number, params = message.get("method"), message.get("id"), message.get("params") or {}
    def answer(**result): send(id=number, result=result)
    def refuse(code, text, **data): send(id=number, error={"code": code, "message": text, "data": data})
    received.append(method)
    if number is None or method is None:
        continue
    version = params.get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")
    if kind in ("old", "fragile", "asks"):
        if method == "initialize": answer(protocolVersion="2024-11-05", capabilities={"tools": {}})
        elif "initialize" not in received:
            if kind == "fragile": break
            refuse(-32601, "Method not found")
        elif method == "tools/list": answer(tools=[{"name": "add", "inputSchema": {"type": "object"}}])
        elif method == "tools/call":
            if kind == "asks":
                send(id=number, method="ping")
                send(id=number, method="roots/list")
                send(method="notifications/message", params={})
            answer(content=[{"type": "text", "text": "5"}])
        else: refuse(-32601, "Method not found")
        continue
    if method == "initialize":
        if kind == "stops": sys.exit("initialize is not supported")
        if kind == "both": answer(protocolVersion=params["protocolVersion"], capabilities={})
        elif kind == "broken": refuse(-32000, "Set DEMO_KEY first")
        else: refuse(-32022, "Unsupported protocol version", supported=[MODERN])
    elif kind == "both" and "initialize" in received:
        if method == "tools/list": answer(tools=[{"name": "add"}])
        else: answer(content=[{"type": "text", "text": "5"}])
    elif kind == "broken": refuse(-32601, "Method not found")
    elif kind == "future": refuse(-32022, "Unsupported protocol version", supported=["2030-01-01"])
    elif version != MODERN or "io.modelcontextprotocol/clientCapabilities" not in params["_meta"]:
        refuse(-32602, "Missing _meta")
    elif method == "server/discover": answer(resultType="complete", supportedVersions=[MODERN])
    elif method == "tools/list":
        page = {"tools": [{"name": "more"}]} if params.get("cursor") else {
            "tools": [{"name": "add"}], "nextCursor": "2"}
        answer(resultType="complete", ttlMs=0, **page)
    elif kind == "input": answer(resultType="input_required", requestState="x")
    else: answer(resultType="complete", content=[{"type": "text", "text": "5"}])
'''


class Running:
    """A client connected to one kind of server, and what that server received."""

    def __init__(self, kind: str, folder: Path) -> None:
        script = folder / "server.py"
        script.write_text(_SERVER)
        self.log = folder / "log"
        self.log.touch()
        self.client = StdioMCPClient(
            kind,
            MCPServerConfig(command=sys.executable, args=[str(script), kind, str(self.log)]),
            request_timeout=5.0,
        )

    @property
    def messages(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    @property
    def methods(self) -> list[str]:
        return [message["method"] for message in self.messages if "method" in message]


OLD_WAY = ["initialize", "notifications/initialized", "tools/list", "tools/call"]
NEW_WAY = ["initialize", "server/discover", "tools/list", "tools/list", "tools/call"]


@pytest.mark.parametrize(
    ("kind", "methods"),
    [
        ("old", OLD_WAY),
        # Stops if it is asked anything before the handshake, as some older servers do.
        ("fragile", OLD_WAY),
        ("both", OLD_WAY),
        ("new", NEW_WAY),
        # Exits at the handshake, so it has to be started again.
        ("stops", NEW_WAY),
    ],
)
async def test_every_kind_of_server_works(kind: str, methods: list[str], tmp_path: Path) -> None:
    running = Running(kind, tmp_path)
    try:
        tools = await running.client.connect()
        assert [tool["name"] for tool in tools] == (["add"] if methods is OLD_WAY else ["add", "more"])
        assert await running.client.call_tool("add", {"a": 2, "b": 3}) == "5"
        assert running.methods == methods
    finally:
        await running.client.aclose()


async def test_a_servers_own_requests_are_not_taken_for_answers(tmp_path: Path) -> None:
    running = Running("asks", tmp_path)
    try:
        await running.client.connect()
        assert await running.client.call_tool("add", {}) == "5"
        assert await running.client.call_tool("add", {}) == "5"
        call = next(m["id"] for m in running.messages if m.get("method") == "tools/call")
        replies = [m for m in running.messages if "method" not in m and m["id"] == call]
        assert replies[0]["result"] == {}
        assert replies[1]["error"]["code"] == -32601
    finally:
        await running.client.aclose()


async def test_a_server_that_needs_input_is_reported_once(tmp_path: Path) -> None:
    running = Running("input", tmp_path)
    try:
        await running.client.connect()
        result = json.loads(await running.client.call_tool("add", {}))
        assert result["is_error"] and "more information" in result["error"]
        assert running.methods.count("tools/call") == 1
    finally:
        await running.client.aclose()


@pytest.mark.parametrize(
    ("kind", "message"),
    [("broken", "Set DEMO_KEY first"), ("future", "Unsupported protocol version")],
)
async def test_the_first_error_is_the_one_shown(kind: str, message: str, tmp_path: Path) -> None:
    running = Running(kind, tmp_path)
    with pytest.raises(RuntimeError, match=message):
        await running.client.connect()
    assert not running.client.is_running


async def test_the_reason_a_server_stops_is_shown() -> None:
    client = StdioMCPClient(
        "demo", MCPServerConfig(command=sys.executable, args=["-c", "raise SystemExit('No key')"])
    )
    start = time.monotonic()
    with pytest.raises(ConnectionError, match="No key"):
        await client.connect()
    assert time.monotonic() - start < 5


async def test_a_command_that_does_not_exist_is_tried_once() -> None:
    client = StdioMCPClient("demo", MCPServerConfig(command="/no/such/command"))
    with pytest.raises(ConnectionError, match="Failed to start"):
        await client.connect()


async def test_a_server_that_never_answers_is_explained() -> None:
    client = StdioMCPClient(
        "demo", MCPServerConfig(command="/bin/sleep", args=["30"]), request_timeout=0.3
    )
    with pytest.raises(ConnectionError, match="did not answer in time"):
        await client.connect()
    assert not client.is_running
