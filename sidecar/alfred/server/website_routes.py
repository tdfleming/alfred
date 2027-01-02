"""REST routes for finding and closing the browser window Alfred uses."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException

from alfred.tools.websites import WebsiteError, Websites


def register_website_routes(
    app: FastAPI, websites: Websites, require_auth: Callable[..., None]
) -> None:
    """Add the /api/website routes."""

    @app.get("/api/website", dependencies=[Depends(require_auth)])
    async def get_website() -> dict[str, Any]:
        return websites.describe()

    @app.post("/api/website/show", dependencies=[Depends(require_auth)])
    async def post_show() -> dict[str, Any]:
        """Bring the window to the front."""
        try:
            shown = await websites.show()
        except WebsiteError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not shown:
            raise HTTPException(status_code=404, detail="No website is open.")
        return websites.describe()

    @app.post("/api/website/close", dependencies=[Depends(require_auth)])
    async def post_close() -> dict[str, Any]:
        await websites.close()
        return websites.describe()
