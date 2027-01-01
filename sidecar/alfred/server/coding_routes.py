"""Coding job REST routes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from alfred.brain.memory import CodingJobRecord, MemoryStore
from alfred.tools.coding import CodingJobManager
from alfred.tools.rex import RexError
from alfred.tools.worktrees import CopyError, suggest_commands


class UseBody(BaseModel):
    """Which changes the user looked at and chose."""

    snapshot: str = Field(min_length=1, max_length=100)


class SendBackBody(BaseModel):
    """What the agent should change."""

    prompt: str = Field(min_length=1, max_length=20_000)


class AnswerBody(BaseModel):
    """The user's answer to what an agent asked."""

    request_id: str
    allow: bool
    for_job: bool = False
    answers: dict[str, list[str]] = Field(default_factory=dict, max_length=20)


async def _or_http_error(work: Awaitable[Any]) -> Any:
    try:
        return await work
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
    except (CopyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def register_coding_routes(
    app: FastAPI,
    jobs_manager: CodingJobManager,
    memory: MemoryStore,
    require_auth: Callable[..., None],
) -> None:
    """Add the /api/coding routes."""

    @app.get("/api/coding/jobs", dependencies=[Depends(require_auth)])
    async def get_coding_jobs(
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        jobs = memory.list_coding_jobs(limit=limit)
        return {
            "jobs": [job.model_dump() for job in jobs],
            "active_project": memory.get_kv("active_project"),
        }

    @app.post("/api/coding/jobs/{job_id}/cancel", dependencies=[Depends(require_auth)])
    async def post_cancel_coding_job(job_id: str) -> dict[str, Any]:
        job = await jobs_manager.cancel_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Coding job '{job_id}' not found")
        return {"job": job.model_dump()}

    @app.get("/api/coding/jobs/{job_id}/review", dependencies=[Depends(require_auth)])
    async def get_review(job_id: str) -> dict[str, Any]:
        found = await _or_http_error(jobs_manager.review(job_id))
        return {**found, "bytes": await _or_http_error(jobs_manager.size_of_copy(job_id))}

    async def changed(work: Awaitable[CodingJobRecord]) -> dict[str, Any]:
        job = await _or_http_error(work)
        return {"job": job.model_dump()}

    @app.post("/api/coding/jobs/{job_id}/check", dependencies=[Depends(require_auth)])
    async def post_check(job_id: str) -> dict[str, Any]:
        return await changed(jobs_manager.check_again(job_id))

    @app.post("/api/coding/jobs/{job_id}/send-back", dependencies=[Depends(require_auth)])
    async def post_send_back(job_id: str, body: SendBackBody) -> dict[str, Any]:
        return await changed(jobs_manager.send_back(job_id, body.prompt))

    @app.post("/api/coding/jobs/{job_id}/answer", dependencies=[Depends(require_auth)])
    async def post_answer(job_id: str, body: AnswerBody) -> dict[str, Any]:
        try:
            jobs_manager.answer(
                job_id, body.request_id, allow=body.allow, for_job=body.for_job, answers=body.answers
            )
        except (CopyError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"answered": True}

    @app.post("/api/coding/jobs/{job_id}/use", dependencies=[Depends(require_auth)])
    async def post_use(job_id: str, body: UseBody) -> dict[str, Any]:
        return await changed(jobs_manager.choose(job_id, use=body.snapshot))

    @app.post("/api/coding/jobs/{job_id}/discard", dependencies=[Depends(require_auth)])
    async def post_discard(job_id: str) -> dict[str, Any]:
        return await changed(jobs_manager.choose(job_id, use=None))

    @app.get("/api/coding/projects", dependencies=[Depends(require_auth)])
    async def get_projects() -> dict[str, Any]:
        """List projects for Settings, with a guess at how each is set up and tested."""

        def find() -> list[dict[str, Any]]:
            coding = jobs_manager.settings.coding
            root = Path(coding.projects_root).expanduser().resolve(strict=False)
            try:
                folders = [str(item) for item in root.iterdir() if item.name[0] != "." and item.is_dir()]
            except OSError:
                folders = []
            allowed = [
                path for path in {*folders, *coding.projects}
                if jobs_manager.safety_guard.check_path_access(path)[0]
            ]
            return [
                {"path": path, "name": Path(path).name, "suggested": suggest_commands(path)}
                for path in sorted(allowed, key=lambda path: Path(path).name.casefold())
            ]

        return {"projects": await asyncio.to_thread(find)}

    @app.post("/api/coding/jobs/{job_id}/open", dependencies=[Depends(require_auth)])
    async def post_open_coding_job(job_id: str) -> dict[str, Any]:
        try:
            opened = await jobs_manager.open_in_rex(job_id=job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Coding job '{job_id}' not found") from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RexError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        updated = memory.get_coding_job(job_id)
        return {
            **opened,
            "job": updated.model_dump() if updated is not None else None,
        }
