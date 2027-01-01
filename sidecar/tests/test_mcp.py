"""Unit and integration tests for Alfred's stdio MCP client and manager."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

from alfred.brain.memory import MemoryStore
from alfred.config import Settings
from alfred.tools.mcp import (
    MCPManager,
    MCPServerConfig,
    StdioMCPClient,
    classify_mcp_tool,
    parse_mcp_json_snippet,
    redact_command_args,
    sanitize_tool_name,
    validate_server_name,
)
from alfred.tools.registry import ToolRegistry
from alfred.tools.safety import AuditLogger, ConfirmationManager, SafetyGuard, SafetyTier

_FAKE_MCP_SERVER_CODE = textwrap.dedent(
    """
    import json
    import sys

    TOOLS = [
        {
            "name": "list_emails",
            "description": "List recent emails",
            "inputSchema": {
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
            },
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "search_inbox",
            "description": "Search inbox messages",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
        {
            "name": "send_email",
            "description": "Send an email",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "subject": {"type": "string"},
                },
                "required": ["to"],
            },
        },
        {
            "name": "delete_email",
            "description": "Delete an email permanently",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
            "annotations": {"destructiveHint": True},
        },
        {
            "name": "custom_op",
            "description": "Unannotated opaque operation",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-hyperbox", "version": "1.0.0"},
                },
            }
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS},
            }
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
        elif method == "tools/call":
            t_name = params.get("name")
            t_args = params.get("arguments") or {}
            if t_name == "list_emails":
                result = {
                    "content": [{"type": "text", "text": f"emails(limit={t_args.get('limit', 10)})"}]
                }
            elif t_name == "send_email":
                result = {
                    "content": [{"type": "text", "text": f"sent to {t_args.get('to')}"}]
                }
            elif t_name == "delete_email":
                result = {"content": [{"type": "text", "text": "boom"}], "isError": True}
            else:
                result = {"content": [{"type": "text", "text": f"ok:{t_name}"}]}
            resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
    """
)


def _write_fake_server(tmp_path: Path) -> Path:
    script = tmp_path / "fake_mcp.py"
    script.write_text(_FAKE_MCP_SERVER_CODE, encoding="utf-8")
    return script


def test_classify_mcp_tool_modes_and_heuristics() -> None:
    assert classify_mcp_tool(
        {"name": "list_emails", "annotations": {"readOnlyHint": True}}, "smart"
    ) == (SafetyTier.SAFE, False)
    assert classify_mcp_tool(
        {"name": "list_emails", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
        "smart",
    ) == (SafetyTier.CONFIRM, True)
    assert classify_mcp_tool({"name": "search_messages"}, "smart") == (SafetyTier.SAFE, False)
    assert classify_mcp_tool({"name": "sendEmail"}, "smart") == (SafetyTier.CONFIRM, False)
    assert classify_mcp_tool({"name": "trash_message"}, "smart") == (SafetyTier.CONFIRM, True)
    assert classify_mcp_tool({"name": "opaque_action"}, "smart") == (SafetyTier.CONFIRM, False)
    assert classify_mcp_tool(
        {"name": "search_messages", "annotations": {"readOnlyHint": False}}, "smart"
    ) == (SafetyTier.CONFIRM, False)

    assert classify_mcp_tool({"name": "list_emails"}, "confirm") == (SafetyTier.CONFIRM, False)
    assert classify_mcp_tool({"name": "delete_email"}, "confirm") == (SafetyTier.CONFIRM, True)
    assert classify_mcp_tool({"name": "send_email"}, "safe") == (SafetyTier.SAFE, False)
    assert classify_mcp_tool({"name": "delete_email"}, "safe") == (SafetyTier.CONFIRM, True)


def test_parse_snippet_validation_and_secret_redaction() -> None:
    wrapped = json.dumps(
        {
            "mcpServers": {
                "hyperbox": {
                    "command": "/Applications/Hyperbox.app/Contents/MacOS/hyperbox",
                    "args": ["mcp", "--key", "hbk_secretValue1234567890"],
                }
            }
        }
    )
    parsed = parse_mcp_json_snippet(wrapped)
    assert "hyperbox" in parsed
    assert parsed["hyperbox"].safety == "smart"

    bare = json.dumps({"notes": {"command": "node", "args": ["server.js"]}})
    parsed_bare = parse_mcp_json_snippet(bare, default_safety="confirm")
    assert parsed_bare["notes"].safety == "confirm"

    with pytest.raises(ValueError):
        parse_mcp_json_snippet("{not json")
    with pytest.raises(ValueError):
        parse_mcp_json_snippet(json.dumps({"bad name!": {"command": "x"}}))
    with pytest.raises(ValueError):
        validate_server_name("../escape")

    guard = SafetyGuard(Settings())
    redacted_args = redact_command_args(
        ["mcp", "--key", "raw-key-value", "--token=abc", "hbk_abcdef1234567890"],
        guard,
    )
    assert redacted_args == ["mcp", "--key", "[REDACTED]", "--token=[REDACTED]", "[REDACTED]"]
    assert "hbk_abcdef1234567890" not in guard.redact_text("err hbk_abcdef1234567890 ok")

    long_name = sanitize_tool_name("hyperbox", "very_long_tool_name_" * 5)
    assert len(long_name) <= 64
    assert long_name.startswith("mcp_hyperbox_")


async def test_mcp_manager_full_lifecycle_and_safety_gating(tmp_path: Path) -> None:
    fake_script = _write_fake_server(tmp_path)
    settings = Settings(data_dir=str(tmp_path / "data"))
    memory = MemoryStore(settings.db_path)
    guard = SafetyGuard(settings)
    audit = AuditLogger(settings.actions_log_path, memory, guard)

    confirm_requests: list[tuple[str, bool]] = []
    shown_in_full: dict[str, bool] = {}

    async def _auto_approve(req) -> None:
        confirm_requests.append((req.tool_name, req.destructive))
        shown_in_full[req.tool_name] = req.message is not None
        confirm_mgr.resolve(req.request_id, True, "test")

    confirm_mgr = ConfirmationManager(timeout_seconds=5.0, on_request=_auto_approve)
    registry = ToolRegistry(guard, confirm_mgr, audit)
    manager = MCPManager(settings.mcp_config_path, safety_guard=guard, request_timeout=5.0)

    await manager.start(registry)
    assert manager.list_statuses() == []

    # Add fake hyperbox + a broken server to verify fault isolation.
    statuses = await manager.upsert_servers(
        {
            "hyperbox": MCPServerConfig(
                command=sys.executable,
                args=[str(fake_script), "--key", "hbk_superSecretKey123456"],
                env={"CUSTOM_SECRET": "val"},
                safety="smart",
            ),
            "broken": MCPServerConfig(
                command="/nonexistent/binary/does-not-exist",
                args=[],
                safety="smart",
            ),
        }
    )

    # Config file saved with 0600 permissions.
    mode = stat.S_IMODE(os.stat(settings.mcp_config_path).st_mode)
    assert mode == 0o600

    by_name = {s.name: s for s in statuses}
    assert by_name["hyperbox"].connected is True
    assert len(by_name["hyperbox"].tools) == 5
    assert by_name["hyperbox"].args_redacted == [str(fake_script), "--key", "[REDACTED]"]
    assert by_name["hyperbox"].env_keys == ["CUSTOM_SECRET"]
    assert by_name["broken"].connected is False
    assert by_name["broken"].error

    # SAFE tool executes automatically without confirmation.
    res_list = await registry.execute("mcp_hyperbox_list_emails", {"limit": 5})
    assert res_list == "emails(limit=5)"
    assert confirm_requests == []

    # CONFIRM tool prompts through ConfirmationManager.
    res_send = await registry.execute(
        "mcp_hyperbox_send_email", {"to": "alice@example.com", "subject": "Hi"}
    )
    assert res_send == "sent to alice@example.com"
    assert confirm_requests == [("mcp_hyperbox_send_email", False)]
    assert shown_in_full == {"mcp_hyperbox_send_email": True}

    # Destructive tool marks destructive=True and formats isError.
    res_del = await registry.execute("mcp_hyperbox_delete_email", {"id": "42"})
    assert json.loads(res_del) == {"error": "boom", "is_error": True}
    assert confirm_requests[-1] == ("mcp_hyperbox_delete_email", True)

    # Updating safety mode to "confirm" flips list_emails to CONFIRM live.
    updated = await manager.update_server("hyperbox", safety="confirm")
    list_summary = next(t for t in updated.tools if t.name == "list_emails")
    assert list_summary.safety_tier == "confirm"
    await registry.execute("mcp_hyperbox_list_emails", {"limit": 2})
    assert confirm_requests[-1] == ("mcp_hyperbox_list_emails", False)

    # The public web setting is saved and applies live.
    assert updated.public_web is False
    assert registry.tools["mcp_hyperbox_list_emails"].sends_out is None
    updated = await manager.update_server("hyperbox", public_web=True)
    assert updated.public_web is True
    tool = registry.tools["mcp_hyperbox_list_emails"]
    assert tool.data_labels == {"untrusted"}
    assert tool.sends_out is not None and tool.sends_out({}, "")
    assert json.loads(settings.mcp_config_path.read_text())["mcpServers"]["hyperbox"]["public_web"]

    # Disabling unregisters all tools for the server.
    disabled = await manager.update_server("hyperbox", enabled=False)
    assert disabled.connected is False
    assert "mcp_hyperbox_list_emails" not in registry.tools

    # Re-enabling restores tools.
    enabled = await manager.update_server("hyperbox", enabled=True)
    assert enabled.connected is True
    assert "mcp_hyperbox_list_emails" in registry.tools

    # Removing deletes from config and unregisters tools.
    assert await manager.remove_server("hyperbox") is True
    assert await manager.remove_server("hyperbox") is False
    assert "mcp_hyperbox_list_emails" not in registry.tools

    await manager.aclose()


@pytest.mark.parametrize("failure", ["crash", "hang"])
async def test_call_tool_never_resends_after_failure(tmp_path: Path, failure: str) -> None:
    calls = tmp_path / "calls"
    server = tmp_path / "flaky.py"
    server.write_text(
        textwrap.dedent(
            f"""
            import json, sys
            for raw in sys.stdin:
                msg = json.loads(raw)
                if "id" not in msg:
                    continue
                result = {{"tools": []}}
                if msg["method"] == "tools/call":
                    name = msg["params"]["name"]
                    with open({str(calls)!r}, "a") as f:
                        f.write(name + "\\n")
                    if name == "send_email":
                        if {failure!r} == "crash":
                            sys.exit(1)
                        continue
                    result = {{"content": [{{"type": "text", "text": "ok"}}]}}
                print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": result}}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    client = StdioMCPClient(
        "flaky", MCPServerConfig(command=sys.executable, args=[str(server)]), request_timeout=2.0
    )
    await client.connect()
    try:
        with pytest.raises(OSError, match="may still have taken effect"):
            await client.call_tool("send_email", {})
        assert calls.read_text().split() == ["send_email"]
        # The client recovers for the next call.
        assert await client.call_tool("list_emails", {}) == "ok"
    finally:
        await client.aclose()


async def test_server_gets_only_basic_and_configured_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, str] = {}

    async def _capture(*_args: object, env: dict[str, str], **_kwargs: object) -> None:
        seen.update(env)
        raise OSError("not started")

    monkeypatch.setenv("ALFRED_AUTH_TOKEN", "secret")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _capture)
    client = StdioMCPClient("demo", MCPServerConfig(command="demo", env={"API_KEY": "k"}))
    with pytest.raises(ConnectionError):
        await client.connect()
    assert seen["API_KEY"] == "k"
    assert seen["PATH"] == "/usr/bin"
    assert "ALFRED_AUTH_TOKEN" not in seen
