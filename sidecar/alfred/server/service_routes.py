"""REST routes for choosing and checking the mail and calendar Alfred uses."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI
from pydantic import BaseModel

from alfred.tools.apple_calendar import ask_calendar
from alfred.tools.apple_mail import check_access
from alfred.tools.services import Services


class CheckBody(BaseModel):
    """Which of Apple's apps to check."""

    kind: Literal["mail", "calendar"]


def register_service_routes(
    app: FastAPI, services: Services, require_auth: Callable[..., None]
) -> None:
    """Add the /api/services routes."""

    @app.get("/api/services", dependencies=[Depends(require_auth)])
    async def get_services() -> dict[str, Any]:
        return services.describe()

    @app.post("/api/services/check", dependencies=[Depends(require_auth)])
    async def post_check(body: CheckBody) -> dict[str, Any]:
        """Try Apple Mail or Calendar. The first time, macOS asks the user for access."""
        if body.kind == "mail":
            return await check_access()
        found = await ask_calendar({"action": "calendars"})
        if "error" in found:
            return {"ok": False, "message": found["error"]}
        calendars = found["calendars"]
        return {
            "ok": True,
            "message": f"Working, with {len(calendars)} calendar{'s' if len(calendars) != 1 else ''}.",
            "calendars": calendars,
        }
