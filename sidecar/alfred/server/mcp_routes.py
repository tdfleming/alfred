"""MCP server REST routes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from alfred.tools.mcp import (
    MCPManager,
    MCPSafetyMode,
    MCPServerConfig,
    parse_mcp_json_snippet,
    validate_server_name,
)


class MCPServerUpsertBody(BaseModel):
    """Request body for POST /api/mcp/servers (Paste JSON or Manual entry)."""

    raw_json: str | None = None
    name: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    safety: MCPSafetyMode = "smart"


class MCPServerUpdateBody(BaseModel):
    """Request body for POST /api/mcp/servers/{name}/update."""

    enabled: bool | None = None
    safety: MCPSafetyMode | None = None
    public_web: bool | None = None


def register_mcp_routes(
    app: FastAPI,
    manager: MCPManager,
    require_auth: Callable[..., None],
) -> None:
    """Add the /api/mcp routes."""

    @app.get("/api/mcp/servers", dependencies=[Depends(require_auth)])
    async def get_mcp_servers() -> dict[str, Any]:
        return {"servers": [s.model_dump() for s in manager.list_statuses()]}

    @app.post("/api/mcp/servers", dependencies=[Depends(require_auth)])
    async def post_mcp_servers(body: MCPServerUpsertBody) -> dict[str, Any]:
        try:
            if body.raw_json is not None and body.raw_json.strip():
                parsed = parse_mcp_json_snippet(body.raw_json, default_safety=body.safety)
            else:
                if not body.name or not body.command:
                    raise ValueError(
                        "Provide either raw_json or both 'name' and 'command'."
                    )
                server_name = validate_server_name(body.name)
                parsed = {
                    server_name: MCPServerConfig(
                        command=body.command,
                        args=body.args,
                        env=body.env,
                        enabled=body.enabled,
                        safety=body.safety,
                    )
                }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        statuses = await manager.upsert_servers(parsed)
        return {
            "servers": [s.model_dump() for s in statuses],
            "added": list(parsed.keys()),
        }

    @app.post("/api/mcp/servers/{name}/reload", dependencies=[Depends(require_auth)])
    async def post_reload_mcp_server(name: str) -> dict[str, Any]:
        try:
            status = await manager.reload_server(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found") from exc
        return {"server": status.model_dump()}

    @app.post("/api/mcp/servers/{name}/update", dependencies=[Depends(require_auth)])
    async def post_update_mcp_server(name: str, body: MCPServerUpdateBody) -> dict[str, Any]:
        try:
            status = await manager.update_server(
                name, enabled=body.enabled, safety=body.safety, public_web=body.public_web
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found") from exc
        return {"server": status.model_dump()}

    @app.delete("/api/mcp/servers/{name}", dependencies=[Depends(require_auth)])
    async def delete_mcp_server(name: str) -> dict[str, Any]:
        removed = await manager.remove_server(name)
        if not removed:
            raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found")
        return {"deleted": True, "name": name}
