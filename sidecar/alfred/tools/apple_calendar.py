"""Reading and changing Apple's calendars, which include iCloud, Google and Exchange accounts."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, ApprovalScope
from alfred.tools.outgoing import named_event
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier
from alfred.tools.services import Services

# Long enough for the user to answer when macOS asks for access.
HELPER_SECONDS = 75.0
MAX_EVENTS = 100
_HELPER = Path(__file__).with_name("calendar_helper.py")

Ask = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def ask_calendar(request: dict[str, Any]) -> dict[str, Any]:
    """Send one request to the helper and return its answer, or an `error`."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(_HELPER),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(HELPER_SECONDS):
            output, _ = await process.communicate(json.dumps(request).encode())
        return dict(json.loads(output))
    except TimeoutError:
        return {"error": "The calendar took too long to answer."}
    except ValueError:
        return {
            "error": "macOS did not let Alfred use the calendar. The user can check System "
            "Settings, under Privacy & Security, Calendars."
        }
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def _moment(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=None)


def busy_times(events: list[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    """Return when events keep the user busy, joined where they overlap."""
    times = sorted(
        (_moment(item["starts"]), _moment(item["ends"]))
        for item in events
        # An all-day event, such as a birthday, rarely means the whole day is taken.
        if not any(item.get(key) for key in ("all_day", "cancelled", "declined", "shown_as_free"))
    )
    joined: list[tuple[datetime, datetime]] = []
    for start, end in times:
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined


def free_times(
    events: list[dict[str, Any]], start: datetime, end: datetime, minutes: int,
    day_starts: int, day_ends: int,
) -> list[tuple[datetime, datetime]]:
    """Return gaps of at least `minutes` within the given hours of each day."""
    busy = busy_times(events)
    gaps = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        at = max(start, day + timedelta(hours=day_starts))
        until = min(end, day + timedelta(hours=day_ends))
        for taken_from, taken_to in busy:
            if taken_to <= at or taken_from >= until:
                continue
            if taken_from - at >= timedelta(minutes=minutes):
                gaps.append((at, taken_from))
            at = max(at, taken_to)
        if until - at >= timedelta(minutes=minutes):
            gaps.append((at, until))
        day += timedelta(days=1)
    return gaps


def clashes(events: list[dict[str, Any]]) -> list[str]:
    """Describe events that overlap."""
    timed = [
        item for item in events
        if not any(item.get(key) for key in ("all_day", "cancelled", "declined", "shown_as_free"))
    ]
    return [
        f"{first['title']} and {second['title']} overlap at {second['starts']}"
        for index, first in enumerate(timed)
        for second in timed[index + 1 :]
        if _moment(second["starts"]) < _moment(first["ends"])
        and _moment(first["starts"]) < _moment(second["ends"])
    ]


_WHEN = "Local date and time like 2027-01-31T15:00, or a date for an all-day event."
_EVENT = {"type": "string", "description": "The `event` value from list_calendar_events, unchanged."}
_REPEATS = {
    "type": "string",
    "enum": ["this", "future"],
    "description": "For a repeating event: only this one, or this and all later ones. Ask the user.",
}
_DETAILS = {
    "title": {"type": "string"},
    "starts": {"type": "string", "description": _WHEN},
    "ends": {"type": "string", "description": _WHEN},
    "location": {"type": "string"},
    "notes": {"type": "string"},
}


class AppleCalendarProvider:
    """Tools for Apple Calendar, offered only while it is the chosen calendar."""

    def __init__(self, services: Services, ask: Ask = ask_calendar) -> None:
        self.services = services
        self._ask = ask

    def _offered(self) -> bool:
        return self.services.uses_apple("calendar")

    async def _request(self, action: str, **details: Any) -> dict[str, Any]:
        hidden = self.services.settings.services.hidden_calendars
        return await self._ask({"action": action, "hidden": hidden, **details})

    def _tool(self, name: str, description: str, properties: dict[str, Any], required: list[str],
              handler: Any, tier: SafetyTier = SafetyTier.SAFE, **extra: Any) -> Tool:
        return Tool(
            name=name,
            description=description,
            parameters={"type": "object", "properties": properties, "required": required},
            safety_tier=tier,
            handler=handler,
            # Anyone can send an invitation, so an event can hold anything.
            data_labels=PRIVATE_AND_UNTRUSTED,
            available=self._offered,
            **extra,
        )

    def get_tools(self) -> list[Tool]:
        span = {
            "from": {"type": "string", "description": "First day or time, like 2027-01-31 or 2027-01-31T09:00."},
            "to": {"type": "string", "description": "Last day or time. A date includes that whole day."},
        }
        return [
            self._tool(
                "list_calendar_events",
                "List the user's events between two dates, with any that overlap.",
                {**span, "text": {"type": "string", "description": "Only events with these words."}},
                ["from", "to"],
                self._list,
                summary_builder=lambda args: f"List events from {args.get('from')} to {args.get('to')}",
            ),
            self._tool(
                "find_free_time",
                "Find gaps between the user's events.",
                {
                    **span,
                    "minutes": {"type": "integer", "description": "How long the gap must be."},
                    "day_starts": {"type": "integer", "description": "Earliest hour, 0 to 23. Default 9."},
                    "day_ends": {"type": "integer", "description": "Latest hour, 1 to 24. Default 18."},
                },
                ["from", "to", "minutes"],
                self._free,
                summary_builder=lambda args: f"Find free time from {args.get('from')} to {args.get('to')}",
            ),
            self._tool(
                "create_calendar_event",
                "Add an event. It can't invite people, so offer to draft an email to them instead.",
                {**_DETAILS, "calendar": {"type": "string", "description": "Leave out for the usual one."}},
                ["title", "starts"],
                self._create,
                SafetyTier.CONFIRM,
                card="event",
                approval_scope=lambda args: ApprovalScope(
                    "service",
                    json.dumps(["create_calendar_event", str(args.get("calendar") or "")]),
                    f"add events to the {args['calendar']} calendar"
                    if args.get("calendar")
                    else "add events to the usual calendar",
                ),
            ),
            self._tool(
                "update_calendar_event",
                "Change an event. Give only what changes.",
                {"event": _EVENT, **_DETAILS, "repeats": _REPEATS},
                ["event"],
                self._update,
                SafetyTier.CONFIRM,
                card="event",
                approval_note="If this event has guests, they may be told.",
            ),
            self._tool(
                "delete_calendar_event",
                "Delete an event.",
                {"event": _EVENT, "repeats": _REPEATS},
                ["event"],
                self._delete,
                SafetyTier.CONFIRM,
                destructive=True,
                approval_note="If this event has guests, they may be told.",
                summary_builder=self._delete_summary,
            ),
        ]

    async def _between(self, args: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        start, end = str(args["from"]), str(args["to"])
        if len(end) == 10:
            try:
                end = (_moment(end) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
            except ValueError:
                pass  # The helper explains what is wrong with it.
        return await self._request("list", **{"from": start, "to": end}), start, end

    async def _list(self, args: dict[str, Any]) -> dict[str, Any]:
        found, _, _ = await self._between(args)
        if "error" in found:
            return found
        events = found["events"]
        if text := str(args.get("text") or "").casefold():
            events = [
                item for item in events
                if all(word in json.dumps(item, ensure_ascii=False).casefold() for word in text.split())
            ]
        result: dict[str, Any] = {"now": f"{datetime.now():%Y-%m-%dT%H:%M}", "events": events[:MAX_EVENTS]}
        if overlapping := clashes(events[:MAX_EVENTS]):
            result["overlapping"] = overlapping
        if len(events) > MAX_EVENTS:
            result["note"] = f"Only the first {MAX_EVENTS} of {len(events)} are shown."
        elif not events:
            result["note"] = "There are no events then."
        return result

    async def _free(self, args: dict[str, Any]) -> dict[str, Any]:
        found, start, end = await self._between(args)
        if "error" in found:
            return found
        now = datetime.now()
        gaps = free_times(
            found["events"], max(_moment(start), now.replace(second=0, microsecond=0)), _moment(end),
            max(int(args["minutes"]), 1),
            min(max(int(args.get("day_starts", 9)), 0), 23),
            min(max(int(args.get("day_ends", 18)), 1), 24),
        )
        return {
            "now": f"{now:%Y-%m-%dT%H:%M}",
            "free": [{"from": f"{a:%Y-%m-%dT%H:%M}", "to": f"{b:%Y-%m-%dT%H:%M}"} for a, b in gaps[:50]],
        }

    async def _with_overlaps(self, result: dict[str, Any]) -> dict[str, Any]:
        """Add what a saved event overlaps, so that the user hears about it."""
        saved = result.get("saved")
        if not saved or saved.get("all_day"):
            return result
        nearby = await self._request("list", **{"from": saved["starts"], "to": saved["ends"]})
        others = [item for item in nearby.get("events", []) if item.get("event") != saved["event"]]
        overlapping = [
            f"{item['title']}, {item['starts']} to {item['ends']}"
            for item in others
            if clashes([saved, item])
        ]
        return {**result, "overlaps_with": overlapping} if overlapping else result

    async def _create(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._with_overlaps(await self._request("create", **args))

    async def _update(self, args: dict[str, Any]) -> dict[str, Any]:
        result = await self._request("update", **args)
        return await self._with_overlaps(result) if args.get("starts") or args.get("ends") else result

    async def _delete(self, args: dict[str, Any]) -> dict[str, Any]:
        return await self._request("delete", **args)

    @staticmethod
    def _delete_summary(args: dict[str, Any]) -> str:
        event = named_event(args.get("event"))
        if event is None:
            return "Delete an event"
        later = " and all later ones" if args.get("repeats") == "future" else ""
        return f"Delete {event}{later}"
