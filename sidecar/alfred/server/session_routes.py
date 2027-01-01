"""Chat session REST routes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query

from alfred.brain.memory import MemoryStore
from alfred.server.runtime import ServerRuntime


def register_session_routes(
    app: FastAPI,
    runtime: ServerRuntime,
    memory: MemoryStore,
    require_auth: Callable[..., None],
) -> None:
    """Add the /api/sessions routes."""
    agent, bus = runtime.agent, runtime.event_bus

    @app.get("/api/sessions", dependencies=[Depends(require_auth)])
    async def get_sessions(
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return {
            "sessions": [s.model_dump() for s in memory.list_sessions(limit=limit)],
            "active_session_id": agent.session_id,
        }

    @app.post("/api/sessions/new", dependencies=[Depends(require_auth)])
    async def post_new_session() -> dict[str, Any]:
        if runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot switch sessions while a turn is in progress",
            )
        agent.session_id = None
        await bus.broadcast("session_changed", {"session_id": None})
        return {"session_id": None}

    @app.get("/api/sessions/{session_id}/messages", dependencies=[Depends(require_auth)])
    async def get_session_messages(
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        if memory.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        return {
            "session_id": session_id,
            "messages": memory.get_messages(session_id, limit=limit),
        }

    @app.post("/api/sessions/{session_id}/select", dependencies=[Depends(require_auth)])
    async def post_select_session(
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        if runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot switch sessions while a turn is in progress",
            )
        if memory.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        agent.session_id = session_id
        await bus.broadcast("session_changed", {"session_id": session_id})
        return {
            "session_id": session_id,
            "messages": memory.get_messages(session_id, limit=limit),
        }

    @app.delete("/api/sessions/{session_id}", dependencies=[Depends(require_auth)])
    async def delete_session(session_id: str) -> dict[str, Any]:
        if session_id == agent.session_id and runtime.has_active_turn():
            raise HTTPException(
                status_code=409,
                detail="Cannot delete the active session while a turn is in progress",
            )
        deleted = memory.delete_session(session_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        if agent.session_id == session_id:
            agent.session_id = None
            await bus.broadcast("session_changed", {"session_id": None})
        return {
            "deleted": True,
            "id": session_id,
            "active_session_id": agent.session_id,
        }
