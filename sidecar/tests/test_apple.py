"""Apple Mail and Apple Calendar, without opening either app."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import EventKit
import pytest

from alfred.brain.memory import MemoryStore
from alfred.config import Settings
from alfred.tools import apple_mail, calendar_helper
from alfred.tools.apple_calendar import AppleCalendarProvider, clashes, free_times
from alfred.tools.apple_mail import AppleMailProvider, MailError, _explain, _people
from alfred.tools.calendar_helper import Problem
from alfred.tools.registry import Tool
from alfred.tools.services import Services


@pytest.fixture
def services(tmp_path: Path) -> Services:
    settings = Settings(data_dir=str(tmp_path))
    return Services(settings, MemoryStore(settings.db_path))


class Mail:
    """Stands in for osascript, and keeps what each script was given."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.output = ""

    async def __call__(self, script: str, *args: str) -> str:
        self.calls.append((script, args))
        return self.output


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mail:
    stand_in = Mail()
    monkeypatch.setattr(apple_mail, "run_script", stand_in)
    return stand_in


def _mail_tools(services: Services) -> dict[str, Tool]:
    return {tool.name: tool for tool in AppleMailProvider(services).get_tools()}


@pytest.mark.parametrize("name", ["SEARCH", "READ", "FOLDERS", "WRITE", "MOVE", "ACCOUNTS"])
def test_mail_scripts_match_mails_own_commands(name: str, tmp_path: Path) -> None:
    done = subprocess.run(
        ["/usr/bin/osacompile", "-o", str(tmp_path / "x.scpt"), "-"],
        input=getattr(apple_mail, name), text=True, capture_output=True, check=False,
    )
    assert done.returncode == 0, done.stderr


async def test_script_arguments_are_only_data() -> None:
    script = apple_mail._HELPERS + (
        "on run argv\nreturn joined({item 1 of argv, count of split(item 2 of argv, recordMark)}, "
        '"|")\nend run'
    )
    tricky = 'x" & (do shell script "echo no") & "\\ é\n'
    assert await apple_mail.run_script(script, tricky, "a\x1eb\x1ec") == f"{tricky}|3"
    with pytest.raises(MailError, match="not here"):
        await apple_mail.run_script('on run argv\nerror "not here"\nend run')


def test_mail_errors_are_explained() -> None:
    assert "Automation" in _explain("execution error: Not authorized to send Apple events to Mail. (-1743)")
    assert "too long" in _explain("execution error: Mail got an error: AppleEvent timed out. (-1712)")
    assert _explain("12:20: execution error: Mail got an error: No such folder. (-1728)") == "No such folder."


async def test_search_and_read(services: Services, mail: Mail) -> None:
    tools = _mail_tools(services)
    rows = [
        "7\x1fINBOX\x1fiCloud\x1fOlder\x1fLee <lee@example.com>\x1f2027-01-01T08:00\x1ftrue\x1ftrue",
        '8\x1fINBOX\x1fiCloud\x1fA "plan"\x1fDana <dana@example.com>\x1f2027-01-02T09:30\x1ffalse\x1ffalse',
    ]
    mail.output = "\x1e".join(["30", *rows])
    found = await tools["search_mail"].handler({"text": "plan", "limit": 900})
    assert [item["subject"] for item in found["messages"]] == ['A "plan"', "Older"]
    assert found["messages"][0]["unread"] and found["messages"][1]["answered"]
    assert "30 matched" in found["note"]
    assert mail.calls[0][1] == ("plan", "inbox", "", "no", "365", "50")

    handle = found["messages"][0]["message"]
    mail.output = ('A "plan"\x1fDana <dana@example.com>\x1fdana@example.com\x1f2027-01-02T09:30\x1f'
                   "sam@example.com\x1f\x1fplan.pdf\x1fHi Sam,\r\rSee you\x1fthere.")
    email = await tools["read_mail"].handler({"message": handle})
    assert mail.calls[1][1] == ("8", "INBOX", "iCloud", 'A "plan"')
    assert email["attachments"] == ["plan.pdf"] and "cc" not in email
    assert email["text"] == "Hi Sam,\n\nSee you\x1fthere."

    mail.output = "0"
    assert "Nothing matched in the last 14 days" in (await tools["search_mail"].handler({}))["note"]
    assert "copied exactly" in (await tools["read_mail"].handler({"message": "8"}))["error"]


async def test_writing(services: Services, mail: Mail) -> None:
    tools = _mail_tools(services)
    reply_to = json.dumps(["8", "INBOX", "iCloud", "Plan"])
    args = {"to": '"Reyes, Dana" <dana@example.com>, lee@example.com', "subject": "Re: Plan",
            "body": "Yes.", "reply_to": reply_to}
    assert (await tools["send_mail"].handler(args))["ok"]
    people = "Reyes, Dana\x1fdana@example.com\x1e\x1flee@example.com"
    assert mail.calls[0][1] == ("send", people, "", "", "Re: Plan", "Yes.", "8", "INBOX", "iCloud", "Plan")
    assert "not been sent" in (await tools["save_mail_draft"].handler({**args, "reply_to": ""}))["saved"]
    assert mail.calls[1][1][0] == "save"
    for bad in ("", "Dana"):
        assert "error" in await tools["send_mail"].handler({**args, "to": bad})
    assert len(mail.calls) == 2

    assert tools["send_mail"].card == "send" and tools["send_mail"].approval_scope is None
    assert tools["save_mail_draft"].card == "draft"
    move = tools["move_mail"]
    assert move.summary_builder is not None
    assert move.summary_builder({"message": reply_to, "folder": "trash"}) == "Move 'Plan' to trash"


def test_addresses() -> None:
    assert _people("") == ""
    assert _people("a@b.co\nc@d.co") == "\x1fa@b.co\x1e\x1fc@d.co"


def _event(title: str, starts: str, ends: str, **more: Any) -> dict[str, Any]:
    return {"title": title, "starts": starts, "ends": ends, **more}


DAY = [
    _event("Stand-up", "2027-01-05T09:30", "2027-01-05T10:00"),
    _event("Dentist", "2027-01-05T11:00", "2027-01-05T12:00"),
    _event("Call", "2027-01-05T11:30", "2027-01-05T12:30"),
    _event("Holiday", "2027-01-05", "2027-01-05", all_day=True),
    _event("Party", "2027-01-05T14:00", "2027-01-05T15:00", declined=True),
]


def test_free_time_and_clashes() -> None:
    def gaps(minutes: int) -> list[str]:
        found = free_times(DAY, datetime(2027, 1, 5), datetime(2027, 1, 7), minutes, 9, 18)
        return [f"{start:%d %H:%M}-{end:%H:%M}" for start, end in found]

    assert gaps(60) == ["05 10:00-11:00", "05 12:30-18:00", "06 09:00-18:00"]
    assert gaps(30)[0] == "05 09:00-09:30"
    assert clashes(DAY) == ["Dentist and Call overlap at 2027-01-05T11:30"]


async def test_calendar_tools(services: Services) -> None:
    asked: list[dict[str, Any]] = []

    async def ask(request: dict[str, Any]) -> dict[str, Any]:
        asked.append(request)
        return {"events": DAY} if request["action"] == "list" else {"ok": True}

    services.settings.services.hidden_calendars = ["secret"]
    tools = {tool.name: tool for tool in AppleCalendarProvider(services, ask).get_tools()}
    listed = await tools["list_calendar_events"].handler({"from": "2027-01-05", "to": "2027-01-05"})
    assert asked[0] == {"action": "list", "hidden": ["secret"], "from": "2027-01-05", "to": "2027-01-06T00:00"}
    assert len(listed["events"]) == 5 and len(listed["overlapping"]) == 1 and listed["now"]
    some = await tools["list_calendar_events"].handler(
        {"from": "2027-01-05", "to": "2027-01-05", "text": "dentist"})
    assert [item["title"] for item in some["events"]] == ["Dentist"]

    handle = json.dumps(["id1", "2027-01-05T11:00", "Dentist"])
    await tools["delete_calendar_event"].handler({"event": handle, "repeats": "future"})
    assert asked[-1]["action"] == "delete" and asked[-1]["repeats"] == "future"
    delete = tools["delete_calendar_event"]
    assert delete.destructive and delete.approval_scope is None and delete.summary_builder is not None
    assert delete.summary_builder({"event": handle, "repeats": "future"}) == (
        "Delete Dentist, Tuesday 5 January 2027, 11:00 and all later ones")
    create = tools["create_calendar_event"]
    assert create.card == "event" and create.approval_scope is not None
    home, other = (create.approval_scope({"calendar": name}) for name in ("Home", "Work"))
    assert home is not None and other is not None and not home.covers(other)


async def test_overlaps_are_reported_after_saving(services: Services) -> None:
    saved = _event("Lunch", "2027-01-05T11:45", "2027-01-05T12:15", event="new")

    async def ask(request: dict[str, Any]) -> dict[str, Any]:
        if request["action"] == "list":
            return {"events": [*DAY, saved]}
        return {"ok": True, "saved": saved}

    tools = {tool.name: tool for tool in AppleCalendarProvider(services, ask).get_tools()}
    added = await tools["create_calendar_event"].handler({"title": "Lunch", "starts": "x"})
    assert added["overlaps_with"] == [
        "Dentist, 2027-01-05T11:00 to 2027-01-05T12:00", "Call, 2027-01-05T11:30 to 2027-01-05T12:30"]
    assert "overlaps_with" not in await tools["update_calendar_event"].handler({"title": "Late lunch"})


class Calendar:
    def __init__(self, name: str, writable: bool = True) -> None:
        self.name, self.writable = name, writable

    def title(self) -> str:
        return self.name

    def calendarIdentifier(self) -> str:
        return self.name.lower()

    def allowsContentModifications(self) -> bool:
        return self.writable


class Store:
    """An event store with made-up events that are never saved."""

    def __init__(self, *events: Any) -> None:
        self.events = events
        self.calendars = [Calendar("Home"), Calendar("Work"), Calendar("Birthdays", writable=False)]

    def calendarsForEntityType_(self, _kind: Any) -> list[Calendar]:
        return self.calendars

    def defaultCalendarForNewEvents(self) -> Calendar:
        return self.calendars[0]

    def predicateForEventsWithStartDate_endDate_calendars_(self, *args: Any) -> Any:
        return args

    def eventsMatchingPredicate_(self, _match: Any) -> tuple[Any, ...]:
        return self.events


def _real_event(**details: Any) -> Any:
    """Make a real EventKit event in memory, which needs no access to any calendar."""
    event = EventKit.EKEvent.eventWithEventStore_(EventKit.EKEventStore.alloc().init())
    calendar_helper.apply(event, details)
    return event


def test_events_are_read_and_changed_correctly() -> None:
    event = _real_event(title="Dentist", starts="2027-01-05T15:00", location="High St")
    shown = calendar_helper.describe(event)
    assert (shown["starts"], shown["ends"]) == ("2027-01-05T15:00", "2027-01-05T16:00")
    assert shown["location"] == "High St" and "all_day" not in shown
    calendar_helper.apply(event, {"ends": "2027-01-05T15:30"})
    calendar_helper.apply(event, {"starts": "2027-01-06T10:00"})  # Keeps its length.
    assert calendar_helper.describe(event)["ends"] == "2027-01-06T10:30"
    calendar_helper.apply(event, {"starts": "2027-01-07", "ends": "2027-01-08", "location": ""})
    shown = calendar_helper.describe(event)
    assert (shown["starts"], shown["ends"], shown["all_day"]) == ("2027-01-07", "2027-01-08", True)
    assert "location" not in shown
    for bad in ({"starts": "tomorrow"}, {"starts": "2027-01-07T10:00", "ends": "2027-01-07T09:00"}):
        with pytest.raises(Problem):
            calendar_helper.apply(event, bad)


def test_only_the_named_event_is_found() -> None:
    event = _real_event(title="Dentist", starts="2027-01-05T15:00")
    store, calendars = Store(event), [Calendar("Home")]
    handle = calendar_helper.describe(event)["event"]
    identifier = str(event.eventIdentifier())
    handle = json.dumps([identifier, *json.loads(handle)[1:]])
    assert calendar_helper.find_event(store, calendars, handle) is event
    for changed in ([identifier, "2027-01-05T16:00", "Dentist"], [identifier, "2027-01-05T15:00", "Party"]):
        with pytest.raises(Problem, match="has changed"):
            calendar_helper.find_event(store, calendars, json.dumps(changed))


def test_calendars_are_chosen_safely() -> None:
    store = Store()
    shown = calendar_helper.visible(store, ["work"])
    assert [item.name for item in shown] == ["Home", "Birthdays"]
    assert calendar_helper.choose_calendar(store, shown, "").name == "Home"
    assert calendar_helper.choose_calendar(store, store.calendars, "work").name == "Work"
    for name in ("Birthdays", "Gym"):
        with pytest.raises(Problem, match="Home"):
            calendar_helper.choose_calendar(store, shown, name)
    start = datetime(2027, 1, 5)
    with pytest.raises(Problem, match="after the start"):
        calendar_helper.fetch(store, shown, start, start)
    with pytest.raises(Problem, match="two years"):
        calendar_helper.fetch(store, shown, start, start + timedelta(days=900))
    assert calendar_helper.fetch(store, [], start, start + timedelta(days=1)) == []
