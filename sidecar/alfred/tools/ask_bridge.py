"""Passes Claude Code's requests for permission to Alfred, as a separate script.

Claude Code starts this as an MCP server with one tool. Each call is sent to the socket named on
the command line, and the answer is returned. It can only ask; Alfred's user decides.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
from typing import Any

_TOOL = {
    "name": "ask",
    "description": "Ask the user for permission.",
    "inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"}}},
}
_lock = threading.Lock()


def _send(message: dict[str, Any]) -> None:
    with _lock:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        sys.stdout.flush()


def _ask(path: str, number: Any, arguments: dict[str, Any]) -> None:
    answer = json.dumps({"behavior": "deny", "message": "Alfred can't be reached."})
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(path)
            connection.sendall(json.dumps(arguments).encode() + b"\n")
            with connection.makefile("r", encoding="utf-8") as reader:
                answer = reader.readline().strip() or answer
    except OSError:
        pass
    _send({"id": number, "result": {"content": [{"type": "text", "text": answer}]}})


def main(path: str) -> None:
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        number, method = message.get("id"), message.get("method")
        if number is None:
            continue
        params = message.get("params") or {}
        if method == "initialize":
            _send({"id": number, "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "alfred", "version": "1"},
            }})
        elif method == "tools/list":
            _send({"id": number, "result": {"tools": [_TOOL]}})
        elif method == "ping":
            _send({"id": number, "result": {}})
        elif method == "tools/call":
            # In a thread, so that other messages are still answered while the user decides.
            threading.Thread(
                target=_ask, args=(path, number, params.get("arguments") or {}), daemon=True
            ).start()
        else:
            _send({"id": number, "error": {"code": -32601, "message": "Not supported."}})


if __name__ == "__main__":
    main(sys.argv[1])
