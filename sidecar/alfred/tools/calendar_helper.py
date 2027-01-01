"""Read or change Apple's calendars, as a separate script.

Takes a request as JSON on stdin and prints the answer as JSON. macOS can end a program that asks
for the calendar without permission, so this must not be Alfred's own process.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta
from typing import Any

import EventKit
from Foundation import NSDate

ACCESS_SECONDS = 60.0


class Problem(Exception):
    """The request can't be done, for a reason the user can act on."""


def parse(text: str) -> datetime:
    """Read a local date, or date and time."""
    try:
        found = datetime.fromisoformat(text)
    except ValueError as exc:
        raise Problem(f"{text} is not a date like 2027-01-31 or 2027-01-31T15:00.") from exc
    # Without a time zone, this is the Mac's own.
    return found.astimezone()


def to_nsdate(when: datetime) -> Any:
    return NSDate.dateWithTimeIntervalSince1970_(when.timestamp())


def stamp(date: Any, all_day: bool = False) -> str:
    when = datetime.fromtimestamp(date.timeIntervalSince1970())
    return f"{when:%Y-%m-%d}" if all_day else f"{when:%Y-%m-%dT%H:%M}"


def open_store() -> Any:
    """Return the calendars, asking the user for access the first time."""
    store = EventKit.EKEventStore.alloc().init()
    status = EventKit.EKEventStore.authorizationStatusForEntityType_(EventKit.EKEntityTypeEvent)
    if status == EventKit.EKAuthorizationStatusNotDetermined:
        answered = threading.Event()
        answer = []

        def done(granted: bool, _error: Any) -> None:
            answer.append(bool(granted))
            answered.set()

        store.requestFullAccessToEventsWithCompletion_(done)
        answered.wait(ACCESS_SECONDS)
        if answer and answer[0]:
            store.reset()
            return store
    elif status == EventKit.EKAuthorizationStatusFullAccess:
        return store
    raise Problem(
        "macOS has not allowed Alfred to use the calendar. The user can turn on full access in "
        "System Settings, under Privacy & Security, Calendars, Alfred."
    )


def visible(store: Any, hidden: list[str]) -> list[Any]:
    calendars = store.calendarsForEntityType_(EventKit.EKEntityTypeEvent)
    return [item for item in calendars if str(item.calendarIdentifier()) not in hidden]


def describe(event: Any) -> dict[str, Any]:
    """Return what matters about an event."""
    all_day = bool(event.isAllDay())
    title = str(event.title() or "")
    starts = stamp(event.startDate(), all_day)
    found: dict[str, Any] = {
        "title": title,
        "starts": starts,
        "ends": stamp(event.endDate(), all_day),
        "calendar": str(event.calendar().title()) if event.calendar() is not None else "",
    }
    if all_day:
        found["all_day"] = True
    if event.location():
        found["location"] = str(event.location())
    if event.hasRecurrenceRules():
        found["repeats"] = True
    guests = []
    for person in event.attendees() or ():
        address = str(person.URL().resourceSpecifier() or "") if person.URL() is not None else ""
        name = str(person.name() or address)
        guests.append(f"{name} <{address}>" if address and address != name else name)
        if person.isCurrentUser():
            if person.participantStatus() == EventKit.EKParticipantStatusDeclined:
                found["declined"] = True
            elif person.participantStatus() == EventKit.EKParticipantStatusPending:
                found["not_answered"] = True
    if guests:
        found["guests"] = guests[:50]
    if event.notes():
        found["notes"] = str(event.notes())[:2_000]
    if event.status() == EventKit.EKEventStatusCanceled:
        found["cancelled"] = True
    if event.availability() == EventKit.EKEventAvailabilityFree:
        found["shown_as_free"] = True
    # Names the event, so that an approval shows which one it is.
    found["event"] = json.dumps([str(event.eventIdentifier() or ""), starts, title], ensure_ascii=False)
    return found


def fetch(store: Any, calendars: list[Any], start: datetime, end: datetime) -> list[Any]:
    """Return events that overlap a time, in order. A repeating event appears once each time."""
    if end <= start:
        raise Problem("The end must be after the start.")
    if end - start > timedelta(days=366 * 2):
        raise Problem("Look at two years or less at a time.")
    if not calendars:
        return []
    match = store.predicateForEventsWithStartDate_endDate_calendars_(
        to_nsdate(start), to_nsdate(end), calendars
    )
    found = list(store.eventsMatchingPredicate_(match) or ())
    return sorted(found, key=lambda event: event.startDate().timeIntervalSince1970())


def find_event(store: Any, calendars: list[Any], handle: str) -> Any:
    """Find the exact event a handle names, refusing if it has changed."""
    try:
        identifier, starts, title = json.loads(handle)
    except ValueError as exc:
        raise Problem("`event` must be copied exactly from list_calendar_events.") from exc
    day = parse(starts)
    for event in fetch(store, calendars, day - timedelta(days=1), day + timedelta(days=2)):
        if (
            str(event.eventIdentifier()) == identifier
            and stamp(event.startDate(), bool(event.isAllDay())) == starts
            and str(event.title() or "") == title
        ):
            return event
    raise Problem("That event is no longer there, or has changed. List the events again.")


def apply(event: Any, request: dict[str, Any]) -> None:
    """Put the given details on an event, leaving the rest as they are."""
    if (title := request.get("title")) is not None:
        event.setTitle_(title)
    if (location := request.get("location")) is not None:
        event.setLocation_(location or None)
    if (notes := request.get("notes")) is not None:
        event.setNotes_(notes or None)
    starts, ends = request.get("starts"), request.get("ends")
    if starts is None and ends is None:
        return
    length = None
    if event.startDate() is not None and event.endDate() is not None:
        length = event.endDate().timeIntervalSinceDate_(event.startDate())
    if starts is not None:
        start = parse(starts)
        event.setAllDay_(len(starts) == 10)
        event.setStartDate_(to_nsdate(start))
        if ends is None:
            # Moved, so it keeps its length. A new event gets an hour.
            event.setEndDate_(to_nsdate(start + timedelta(seconds=length or 3600)))
    if ends is not None:
        event.setEndDate_(to_nsdate(parse(ends)))
    if event.endDate().timeIntervalSinceDate_(event.startDate()) < 0:
        raise Problem("The event would end before it starts.")


def save(store: Any, event: Any, span: str) -> None:
    which = EventKit.EKSpanFutureEvents if span == "future" else EventKit.EKSpanThisEvent
    ok, error = store.saveEvent_span_commit_error_(event, which, True, None)
    if not ok:
        raise Problem(f"The calendar refused it: {error.localizedDescription() if error else 'no reason given'}")


def choose_calendar(store: Any, calendars: list[Any], name: str) -> Any:
    writable = [item for item in calendars if item.allowsContentModifications()]
    if name:
        found = [item for item in writable if str(item.title()).casefold() == name.casefold()]
        if len(found) != 1:
            names = ", ".join(sorted(str(item.title()) for item in writable))
            reason = "More than one calendar is" if found else "No calendar Alfred can change is"
            raise Problem(f"{reason} named {name}. There are: {names}.")
        return found[0]
    default = store.defaultCalendarForNewEvents()
    if default is not None and any(
        item.calendarIdentifier() == default.calendarIdentifier() for item in writable
    ):
        return default
    raise Problem("Say which calendar to use.")


def handle(request: dict[str, Any]) -> dict[str, Any]:
    """Carry out one request."""
    store = open_store()
    calendars = visible(store, request.get("hidden", []))
    action = request["action"]
    if action == "calendars":
        return {
            "calendars": [
                {
                    "id": str(item.calendarIdentifier()),
                    "name": str(item.title()),
                    "account": str(item.source().title()) if item.source() is not None else "",
                }
                for item in visible(store, [])
            ]
        }
    if action == "list":
        events = fetch(store, calendars, parse(request["from"]), parse(request["to"]))
        return {"events": [describe(event) for event in events]}
    if action == "create":
        event = EventKit.EKEvent.eventWithEventStore_(store)
        event.setCalendar_(choose_calendar(store, calendars, request.get("calendar") or ""))
        apply(event, request)
        save(store, event, "this")
        return {"ok": True, "saved": describe(event)}
    event = find_event(store, calendars, request["event"])
    if not event.calendar().allowsContentModifications():
        raise Problem("That calendar can't be changed, only read.")
    if event.hasRecurrenceRules() and request.get("repeats") not in ("this", "future"):
        raise Problem(
            "This event repeats. Ask the user whether to change only this one, or this and all "
            "later ones, and set `repeats`."
        )
    if action == "update":
        apply(event, request)
        save(store, event, request.get("repeats") or "this")
        return {"ok": True, "saved": describe(event)}
    if action == "delete":
        span = (
            EventKit.EKSpanFutureEvents
            if request.get("repeats") == "future"
            else EventKit.EKSpanThisEvent
        )
        ok, error = store.removeEvent_span_commit_error_(event, span, True, None)
        if not ok:
            raise Problem(f"The calendar refused it: {error.localizedDescription() if error else ''}")
        return {"ok": True}
    raise Problem(f"Unknown request: {action}")


def main() -> None:
    try:
        answer = handle(json.load(sys.stdin))
    except Problem as problem:
        answer = {"error": str(problem)}
    json.dump(answer, sys.stdout)


if __name__ == "__main__":
    main()
