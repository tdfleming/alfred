"""Choosing which mail and calendar Alfred uses."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from alfred.brain.agent import Agent
from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.server import service_routes
from alfred.tools.outgoing import card_kind, describe_message, must_be_read
from alfred.tools.services import Server, Services, offers, tool_kind
from alfred.user_settings import SettingsError, SettingsStore

HYPERBOX = ("search_threads", "read_thread", "create_draft", "send_draft", "list_events",
            "create_event", "respond_to_invitation", "find_people", "list_themes")
SLACK = ("post_message", "read_thread", "search_messages", "list_channels")


@pytest.fixture
def services(tmp_path: Path) -> Services:
    settings = Settings(data_dir=str(tmp_path))
    return Services(settings, MemoryStore(settings.db_path))


def _connect(services: Services, *servers: Server) -> None:
    services.servers = lambda: list(servers)


def _server(name: str, tools: tuple[str, ...], connected: bool = True, enabled: bool = True) -> Server:
    return Server(name, enabled, connected, tools if connected else ())


def test_tools_and_servers_are_recognized() -> None:
    assert [tool_kind(name) for name in HYPERBOX] == [
        "mail", "mail", "mail", "mail", "calendar", "calendar", "calendar", None, None]
    assert offers(HYPERBOX, "mail") and offers(HYPERBOX, "calendar")
    assert not offers(SLACK, "mail") and not offers(SLACK, "calendar")
    assert offers(["gmail_search", "getEmail"], "mail")


def test_automatic_choice_stays_with_the_same_server(services: Services) -> None:
    assert services.provider("mail").label == "Apple Mail"
    hyperbox = _server("hyperbox", HYPERBOX)
    _connect(services, _server("slack", SLACK), hyperbox)
    assert services.provider("mail").server == "hyperbox"
    assert services.provider("calendar").server == "hyperbox"

    # Another that sorts first doesn't take over, and being disconnected changes nothing.
    _connect(services, _server("another", ("list_emails",)), hyperbox)
    assert services.provider("mail").server == "hyperbox"
    for store in (services, Services(services.settings, services.memory)):
        _connect(store, _server("another", ("list_emails",)), _server("hyperbox", (), False))
        provider = store.provider("mail")
        assert (provider.server, provider.connected) == ("hyperbox", False)
        assert "not connected" in store.prompt()

    _connect(services, _server("hyperbox", (), False, enabled=False))
    assert services.provider("mail").choice == "apple"


def test_only_the_chosen_service_is_offered(services: Services) -> None:
    _connect(services, _server("hyperbox", HYPERBOX), _server("slack", SLACK))
    assert all(services.shows("hyperbox", name) for name in HYPERBOX)
    services.settings.services.mail = "apple"
    shown = [name for name in HYPERBOX if services.shows("hyperbox", name)]
    assert shown == ["list_events", "create_event", "respond_to_invitation", "find_people", "list_themes"]
    assert all(services.shows("slack", name) for name in SLACK)
    services.settings.services.mail = "off"
    assert "Mail: turned off" in services.prompt()
    services.settings.services.mail = "mcp:gone"
    assert not services.provider("mail").connected
    services.settings.services.mail = "mcp:slack"
    assert services.provider("mail").server == "slack"


def test_settings_lists_the_choices(services: Services) -> None:
    _connect(services, _server("slack", SLACK), _server("hyperbox", HYPERBOX),
             _server("old", (), enabled=False))
    mail = services.describe()["mail"]
    assert mail["using"] == "mcp:hyperbox"
    assert [option["value"] for option in mail["options"]] == [
        "auto", "apple", "mcp:hyperbox", "mcp:slack", "off"]
    assert mail["options"][3]["label"] == "slack (no mail tools found)"


def test_choices_are_checked(services: Services) -> None:
    store = SettingsStore(services.settings)
    for bad in ("gmail", "mcp:", "mcp:a b", ""):
        with pytest.raises(SettingsError):
            store.update({"services.mail": bad})
    store.update({"services.mail": "mcp:hyperbox", "services.calendar": "apple"})
    assert services.settings.services.mail == "mcp:hyperbox"


async def test_apple_tools_follow_the_choice(tmp_path: Path) -> None:
    settings = Settings(data_dir=str(tmp_path))
    memory = MemoryStore(settings.db_path)
    registry, _ = build_tool_registry(settings, memory)

    def offered() -> set[str]:
        names = {schema["function"]["name"] for schema in registry.openai_schemas()}
        return names & {"send_mail", "search_mail", "list_calendar_events"}

    assert offered() == {"send_mail", "search_mail", "list_calendar_events"}
    settings.services.mail = "off"
    assert offered() == {"list_calendar_events"}
    # Even if the model remembers it from earlier in the chat.
    result = json.loads(await registry.execute("send_mail", {"to": "a@b.co", "subject": "", "body": ""}))
    assert result["status"] == "unavailable"

    agent = Agent(None, memory, settings, registry=registry, session_id="s")  # type: ignore[arg-type]
    prompt = agent.build_system_prompt()
    assert "Calendar: Apple Calendar." in prompt and "Mail: turned off" in prompt
    assert prompt.splitlines()[-1].startswith("Today is ")


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("send_draft", "send"), ("create_draft", "draft"), ("update_draft", "draft"),
        ("draft_reply", "draft"), ("delete_draft", None), ("list_drafts", None),
        ("create_event", "event"), ("updateEvent", "event"), ("delete_event", None),
        ("list_events", None), ("find_free_time", None), ("create_theme", None),
    ],
)
def test_cards(name: str, kind: str | None) -> None:
    assert card_kind(name) == kind


def _card(kind: Any, args: dict[str, Any]) -> Any:
    return describe_message(args, known=set(), has_secret=lambda _text: False, kind=kind)


def test_event_and_draft_cards() -> None:
    event = {"end": "2027-01-05T16:00", "start": "2027-01-05T15:00", "title": "Plan", "calendar": "Home"}
    card = _card("event", event)
    assert [field.label for field in card.fields] == ["Title", "Starts", "Ends", "Calendar"]
    assert card.headline == "Save the event Plan, Tuesday 5 January 2027, 15:00"
    assert card.warnings == [] and not must_be_read(card)
    assert not must_be_read(_card("event", {**event, "guests": []}))
    guests = _card("event", {**event, "guests": ["dana@example.com"]})
    assert "guests may be told" in guests.warnings[0] and must_be_read(guests)

    draft = _card("draft", {"to": ["dana@example.com"], "body": "Hi", "subject": "Plan"})
    assert draft.button == "Save draft" and draft.warnings == [] and not must_be_read(draft)
    assert draft.headline == "Save a draft to dana@example.com: Plan"


def test_service_routes(services: Services, monkeypatch: pytest.MonkeyPatch) -> None:
    found: dict[str, Any] = {"calendars": [{"id": "1", "name": "Home", "account": "iCloud"}]}

    async def check_access() -> dict[str, Any]:
        return {"ok": True, "message": "Working."}

    async def ask_calendar(request: dict[str, Any]) -> dict[str, Any]:
        assert request == {"action": "calendars"}
        return found

    monkeypatch.setattr(service_routes, "check_access", check_access)
    monkeypatch.setattr(service_routes, "ask_calendar", ask_calendar)

    def require_auth(authorization: str = Header(default="")) -> None:
        if authorization != "Bearer t":
            raise HTTPException(401)

    app = FastAPI()
    service_routes.register_service_routes(app, services, require_auth)
    signed_in = {"Authorization": "Bearer t"}
    with TestClient(app) as client:
        assert client.get("/api/services").status_code == 401
        assert client.post("/api/services/check", json={"kind": "mail"}).status_code == 401

        described = client.get("/api/services", headers=signed_in).json()
        assert described["mail"]["label"] == "Apple Mail"

        def check(kind: str) -> Any:
            return client.post("/api/services/check", json={"kind": kind}, headers=signed_in)

        assert check("files").status_code == 422
        assert check("mail").json() == {"ok": True, "message": "Working."}
        assert check("calendar").json() == {
            "ok": True, "message": "Working, with 1 calendar.", "calendars": found["calendars"]}
        found = {"error": "Not allowed."}
        assert check("calendar").json() == {"ok": False, "message": "Not allowed."}


def test_event_cards_name_the_day() -> None:
    def describe(args: dict[str, Any]) -> Any:
        return describe_message(args, known=set(), has_secret=lambda _text: False, kind="event")

    added = describe({"title": "Dentist", "starts": "2027-01-05T15:00"})
    assert added.headline == "Save the event Dentist, Tuesday 5 January 2027, 15:00"
    handle = json.dumps(["E1", "2027-01-05T15:00", "Dentist"])
    moved = describe({"event": handle, "starts": "2027-01-06"})
    assert moved.headline == (
        "Change Dentist, Tuesday 5 January 2027, 15:00 to Wednesday 6 January 2027")
    assert (moved.fields[0].label, moved.fields[0].editable) == ("Event", False)
    # Anything else is shown as it is.
    assert describe({"event": "E1", "starts": "2027-02-30"}).headline == "Save the event, 2027-02-30"
