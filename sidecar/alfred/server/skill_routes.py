"""REST routes for reviewing skills and turning them on or off."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from alfred.tools.skills import SkillError, SkillStore

# macOS's own folder chooser, which also lets Alfred read the folder the user picks.
_CHOOSE_FOLDER = (
    "tell current application to activate",
    'POSIX path of (choose folder with prompt "Choose a skill folder, which contains SKILL.md")',
)


class SkillBody(BaseModel):
    """Names a skill by its ID."""

    id: str


class SkillSwitchBody(SkillBody):
    """Request body for PATCH /api/skills. The digest identifies what the user reviewed."""

    on: bool
    digest: str = ""


async def choose_folder() -> Path | None:
    """Ask the user for a folder, returning None if they cancel."""
    script = [part for line in _CHOOSE_FOLDER for part in ("-e", line)]
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript", *script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    output, _ = await process.communicate()
    chosen = output.decode("utf-8", errors="replace").strip()
    return Path(chosen) if process.returncode == 0 and chosen else None


def register_skill_routes(
    app: FastAPI, store: SkillStore, require_auth: Callable[..., None]
) -> None:
    """Add the /api/skills routes."""

    def listing() -> dict[str, Any]:
        return {"skills": store.describe()}

    def rejected(exc: SkillError) -> HTTPException:
        return HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/skills", dependencies=[Depends(require_auth)])
    def get_skills() -> dict[str, Any]:
        return listing()

    @app.post("/api/skills/review", dependencies=[Depends(require_auth)])
    def post_review(body: SkillBody) -> dict[str, Any]:
        try:
            return store.review(body.id)
        except SkillError as exc:
            raise rejected(exc) from exc

    @app.patch("/api/skills", dependencies=[Depends(require_auth)])
    def patch_skill(body: SkillSwitchBody) -> dict[str, Any]:
        try:
            store.set_on(body.id, body.on, body.digest)
        except SkillError as exc:
            raise rejected(exc) from exc
        return listing()

    @app.post("/api/skills/add", dependencies=[Depends(require_auth)])
    async def post_add() -> dict[str, Any]:
        """Let the user choose a folder on this Mac, and copy it in turned off."""
        folder = await choose_folder()
        if folder is None:
            return {"added": None, **listing()}
        try:
            added = await asyncio.to_thread(store.add, folder)
        except SkillError as exc:
            raise rejected(exc) from exc
        return {"added": added, **listing()}

    @app.post("/api/skills/reveal", dependencies=[Depends(require_auth)])
    async def post_reveal(body: SkillBody) -> dict[str, Any]:
        try:
            folder = store.folder(body.id)
        except SkillError as exc:
            raise rejected(exc) from exc
        process = await asyncio.create_subprocess_exec("/usr/bin/open", "-R", str(folder))
        return {"opened": await process.wait() == 0}
