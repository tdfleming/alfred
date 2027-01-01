"""REST routes for choosing which folders can be searched, and opening files."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from alfred.server.choose import choose_folder
from alfred.server.settings_routes import SettingsService
from alfred.tools.documents import DOCUMENT_TYPES, folder_problem, is_searchable
from alfred.tools.safety import SafetyGuard

# Opening these only shows them. Anything else might run, so it is shown in Finder instead.
_SAFE_TO_OPEN = DOCUMENT_TYPES | {".txt", ".md", ".csv"}


class PathBody(BaseModel):
    """Names a file or folder on this Mac."""

    path: str = Field(max_length=4096)


def register_folder_routes(
    app: FastAPI, service: SettingsService, guard: SafetyGuard, require_auth: Callable[..., None]
) -> None:
    """Add the /api/folders and /api/files routes."""
    settings = service.settings

    async def listing() -> dict[str, Any]:
        folders = list(settings.files.search_folders)
        problems = await asyncio.gather(*(folder_problem(folder) for folder in folders))
        return {
            "folders": [
                {"path": folder, "problem": problem}
                for folder, problem in zip(folders, problems, strict=True)
            ]
        }

    @app.get("/api/folders", dependencies=[Depends(require_auth)])
    async def get_folders() -> dict[str, Any]:
        return await listing()

    @app.post("/api/folders/add", dependencies=[Depends(require_auth)])
    async def post_add() -> dict[str, Any]:
        chosen = await choose_folder("Choose a folder that Alfred may search")
        if chosen is not None:
            folder = str(chosen.resolve())
            current = settings.files.search_folders
            if folder not in current:
                try:
                    await service.update({"files.search_folders": [*current, folder]})
                except HTTPException as exc:
                    if isinstance(exc.detail, dict):
                        reason = " ".join(exc.detail.values())
                        raise HTTPException(exc.status_code, f"That folder {reason}.") from exc
                    raise
        return await listing()

    @app.post("/api/folders/remove", dependencies=[Depends(require_auth)])
    async def post_remove(body: PathBody) -> dict[str, Any]:
        kept = [folder for folder in settings.files.search_folders if folder != body.path]
        await service.update({"files.search_folders": kept})
        return await listing()

    @app.post("/api/files/open", dependencies=[Depends(require_auth)])
    async def post_open(body: PathBody) -> dict[str, Any]:
        path = Path(body.path)
        if not path.is_absolute() or not path.is_file():
            raise HTTPException(status_code=404, detail="That file no longer exists.")
        if not is_searchable(path, settings) or not guard.check_path_access(path)[0]:
            raise HTTPException(status_code=403, detail="That file is not in a folder you chose.")
        shown = [] if path.suffix.lower() in _SAFE_TO_OPEN else ["-R"]
        process = await asyncio.create_subprocess_exec("/usr/bin/open", *shown, str(path))
        return {"opened": await process.wait() == 0}
