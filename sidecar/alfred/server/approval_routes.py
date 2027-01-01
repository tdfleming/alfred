"""REST routes for viewing and changing saved approval rules."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from alfred.tools.registry import ToolRegistry


class ToolRuleBody(BaseModel):
    """Request body for POST /api/approvals. Allow rules come only from a confirmation card."""

    tool_name: str
    effect: Literal["ask", "deny"]


def register_approval_routes(
    app: FastAPI, registry: ToolRegistry, require_auth: Callable[..., None]
) -> None:
    """Add the /api/approvals routes."""
    store = registry.approvals
    if store is None:
        return

    @app.get("/api/approvals", dependencies=[Depends(require_auth)])
    async def get_approvals() -> dict[str, Any]:
        return {"rules": store.list_rules(), "tools": sorted(registry.tools)}

    @app.post("/api/approvals", dependencies=[Depends(require_auth)])
    async def post_approval(body: ToolRuleBody) -> dict[str, Any]:
        if body.tool_name not in registry.tools:
            raise HTTPException(status_code=422, detail=f"Unknown tool: {body.tool_name}")
        return {"id": store.add_tool_rule(body.tool_name, body.effect)}

    @app.delete("/api/approvals/{rule_id}", dependencies=[Depends(require_auth)])
    async def delete_approval(rule_id: int) -> dict[str, Any]:
        if not store.delete_rule(rule_id):
            raise HTTPException(status_code=404, detail="That rule no longer exists.")
        return {"deleted": True}
