"""Chat session REST routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from alfred.brain.memory import MemoryStore
from alfred.server.runtime import ServerRuntime
from alfred.tools.history import list_notes, search_all
from alfred.tools.safety import SafetyGuard


class SessionPatchBody(BaseModel):
    """Request body for PATCH /api/sessions/{id}; anything left out stays as it is."""

    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] | None = None
    pinned: bool | None = None


class OpenNoteBody(BaseModel):
    """Request body for POST /api/notes/open."""

    name: str = Field(max_length=300)


def register_session_routes(
    app: FastAPI,
    runtime: ServerRuntime,
    memory: MemoryStore,
    guard: SafetyGuard,
    require_auth: Callable[..., None],
) -> None:
    """Add the /api/sessions, search and note routes."""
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
            "messages": memory.get_messages(session_id, limit=limit, include_steps=True),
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
            "messages": memory.get_messages(session_id, limit=limit, include_steps=True),
        }

    @app.patch("/api/sessions/{session_id}", dependencies=[Depends(require_auth)])
    async def patch_session(session_id: str, body: SessionPatchBody) -> dict[str, Any]:
        if not memory.update_session(session_id, title=body.title, pinned=body.pinned):
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        summary = memory.get_session(session_id)
        return {"session": summary.model_dump() if summary else None}

    @app.get("/api/search", dependencies=[Depends(require_auth)])
    def get_search(q: str = Query(max_length=300)) -> dict[str, Any]:
        """Search everything for the HUD. Nothing here reaches the model."""
        found = search_all(q, settings=agent.settings, memory=memory, guard=guard)
        return {
            kind: [item.model_dump(exclude={"message_id"}) for item in items]
            for kind, items in found.items()
        }

    @app.post("/api/notes/open", dependencies=[Depends(require_auth)])
    async def post_open_note(body: OpenNoteBody) -> dict[str, Any]:
        # Chosen from the real files, so a name can't point anywhere else.
        path = next((p for p in list_notes(agent.settings, guard) if p.name == body.name), None)
        if path is None:
            raise HTTPException(status_code=404, detail="That note no longer exists")
        process = await asyncio.create_subprocess_exec("/usr/bin/open", str(path))
        if await process.wait() != 0:
            raise HTTPException(status_code=500, detail="The note could not be opened")
        return {"opened": True}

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
