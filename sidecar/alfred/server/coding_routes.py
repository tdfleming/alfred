"""Coding job REST routes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query

from alfred.brain.memory import MemoryStore
from alfred.tools.coding import CodingJobManager
from alfred.tools.rex import RexError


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
