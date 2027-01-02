"""Using other Mac apps: what is off limits, what is asked, and what a real app does."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from alfred.brain.memory import MemoryStore
from alfred.cli import build_tool_registry
from alfred.config import Settings
from alfred.tools import input as input_module
from alfred.tools import mac_apps as module
from alfred.tools.accessibility import UNNAMED, Apps, Item, View, _line
from alfred.tools.eyes import DisplayGeometry, EyesToolProvider
from alfred.tools.input import InputToolProvider, click_target
from alfred.tools.mac_apps import AppError, MacApps, is_risky
from alfred.tools.off_limits import RunningApp, is_alfred, why_off_limits
from alfred.tools.registry import Preview, ToolRegistry, Turn, current_turn
from alfred.tools.safety import ConfirmationManager, ConfirmRequest, SafetyGuard
from evals.made_up_app import MadeUpApp, OnlyErrands

NOTES = RunningApp(501, "Notes", "com.apple.Notes", 1)
KEYCHAIN = RunningApp(502, "Keychain Access", "com.apple.keychainaccess", 1)
SETTINGS = RunningApp(503, "System Settings", "com.apple.systempreferences", 1)
CODE = RunningApp(504, "Code", "com.microsoft.VSCode", 1)
ALFRED = RunningApp(505, "Alfred", "com.tony.alfred", 1)


class FakeApps(Apps):
    """Stands in for the Mac, with one window whose items can change."""

    def __init__(self, *items: Item, app: RunningApp = NOTES, **view: Any) -> None:
        super().__init__()
        self.app = app
        self.items = list(items)
        self.text = view.pop("text", "")
        self.view = view
        self.order = [app]
        self.focused = ("", False)
        self.did: list[Any] = []
        self.quiet = 60.0
        self.ready = True
        self.offers = ["Home", "Work"]

    def trusted(self) -> bool:
        return True

    def find(self, name: str) -> RunningApp | None:
        return next((app for app in self.order if app.name.casefold() == name.casefold()), None)

    def front(self, skip: Any = None) -> RunningApp | None:
        return next((app for app in self.order if skip is None or not skip(app)), None)

    def at(self, x: float, y: float) -> list[RunningApp]:
        return self.order[:1]

    def focused_name(self, app: RunningApp) -> tuple[str, bool]:
        return self.focused

    def quiet_for(self) -> float:
        return self.quiet

    def look(self, app: RunningApp) -> View:
        numbered = dict(enumerate(self.items, 1))
        lines = [f"[{n}] {_line(item, {})}" for n, item in numbered.items()]
        return View(text="\n".join(filter(None, [self.text, *lines])), items={
            n: Item(item, item.kind, item.name, item.value, item.secret, item.enabled)
            for n, item in numbered.items()
        }, **self.view)

    def current(self, item: Item) -> Item | None:
        return next((now for now in self.items if now is item.element), None)

    def press(self, item: Item) -> bool:
        self.did.append(("press", item.name))
        if item.kind == "checkbox":
            item.element.value = "off" if item.element.value == "on" else "on"
        return True

    def type_into(self, item: Item, value: str) -> bool:
        self.did.append(("type", item.name, value))
        item.element.value = value
        return True

    def choose(self, item: Item, value: str) -> str | None:
        return None if value in self.offers else f"does not offer {value!r}"

    def find_menu_item(self, app: RunningApp, path: list[str]) -> tuple[Any, list[str]]:
        return (object(), []) if path[-1] != "Missing" else (None, ["New Note"])

    def menu_ready(self, app: RunningApp, path: list[str]) -> bool:
        return self.ready

    def use_menu(self, app: RunningApp, path: list[str]) -> bool:
        self.did.append(("menu", *path))
        return True

    def bring_to_front(self, app: RunningApp) -> bool:
        self.did.append(("front", app.name))
        self.ready = True
        self.order.sort(key=lambda other: other != app)
        return True


class User:
    """Answers cards, and keeps them."""

    def __init__(self) -> None:
        self.cards: list[ConfirmRequest] = []
        self.approve = True
        self.choice: str | None = None
        self.edits: dict[str, str] | None = None
        # Something that happens while the card is shown.
        self.meanwhile: Any = None
        self.manager = ConfirmationManager(timeout_seconds=5.0, on_request=self._answer)

    def _answer(self, card: ConfirmRequest) -> None:
        self.cards.append(card)
        if self.meanwhile is not None:
            self.meanwhile()
        edits = self.edits if card.message is not None else None
        self.manager.resolve(card.request_id, self.approve, "ui_click", self.choice, edits=edits)


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_SETTLE_SECONDS", 0.0)
    current_turn.set(Turn("turn-1", "chat"))


@pytest.fixture
def user() -> User:
    return User()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=str(tmp_path / "data"))


@pytest.fixture
def registry(settings: Settings, user: User) -> ToolRegistry:
    return build_tool_registry(settings, MemoryStore(settings.db_path), confirm_mgr=user.manager)[0]


async def use(registry: ToolRegistry, name: str, **args: Any) -> dict[str, Any]:
    return dict(json.loads(await registry.execute(name, args, session_id="chat")))


async def looking(registry: ToolRegistry, apps: FakeApps) -> dict[str, Any]:
    registry.mac_apps.apps = apps  # type: ignore[union-attr]
    return await use(registry, "look_at_app", app=apps.app.name)


# What is off limits


@pytest.mark.parametrize("app", [
    ALFRED, KEYCHAIN,
    RunningApp(9, "x", "com.apple.SecurityAgent"), RunningApp(9, "x", "com.apple.UserNotificationCenter"),
    RunningApp(9, "x", "com.apple.Passwords"), RunningApp(9, "x", "com.1password.1password"),
    RunningApp(9, "x", "com.apple.Terminal"), RunningApp(9, "x", "com.googlecode.iterm2"),
    RunningApp(9, "x", "com.apple.ScriptEditor2"), RunningApp(9, "x", "com.apple.Safari"),
    RunningApp(9, "x", "com.google.Chrome"), RunningApp(9, "x", "org.mozilla.firefox"),
    RunningApp(9, "Terminal"), RunningApp(os.getpid(), "python"), RunningApp(os.getppid(), "x"),
    RunningApp(9, "python", "", os.getpid()),
])
def test_off_limits(app: RunningApp) -> None:
    assert "off limits" in str(why_off_limits(app))


@pytest.mark.parametrize("app", [NOTES, SETTINGS, CODE, RunningApp(9, "Finder", "com.apple.finder"),
                                 RunningApp(9, "Reminders", "com.apple.reminders")])
def test_other_apps_are_allowed(app: RunningApp) -> None:
    assert why_off_limits(app) is None


@pytest.mark.parametrize(("command", "allowed"), [
    ("security dump-keychain", False), ("security -q dump-keychain -d", False),
    ("/usr/bin/security find-generic-password -wa wifi", False),
    ("echo hi; security find-internet-password -s x", False), ("security export -k login", False),
    ("security -i < commands", False), ("tccutil reset Accessibility", False),
    ("""osascript -e 'tell application "System Events" to keystroke "a"'""", False),
    ("""osascript -e 'tell app "System Events" to click button 1 of window 1 of process "Mail"'""", False),
    ("""osascript -e 'tell application "Terminal" to do script "ls"'""", False),
    ("""osascript -e 'tell application "Keychain Access" to activate'""", False),
    ("""osascript -l JavaScript -e 'Application("Safari").windows()'""", False),
    ("security find-identity -v", True), ("grep -r security exports.py", True),
    ("""osascript -e 'display notification "Terminal build done"'""", True),
    ("""osascript -e 'tell app "System Events" to tell appearance preferences to set dark mode to true'""",
     True),
    ("""osascript -e 'tell application "Music" to pause'""", True),
])
def test_commands_that_would_get_around_it(settings: Settings, command: str, allowed: bool) -> None:
    assert SafetyGuard(settings).check_shell_command(command)[0] is allowed


async def test_apps_off_limits_are_never_looked_at(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(Item(None, "button", "Show password"), app=KEYCHAIN)
    assert "off limits" in (await looking(registry, apps))["error"]
    # It isn't open, and opening it wouldn't help.
    registry.mac_apps.apps = FakeApps()  # type: ignore[union-attr]
    for name in ("Keychain Access", "Terminal", "Safari"):
        assert "off limits" in (await use(registry, "look_at_app", app=name))["error"]
    assert "open_app" in (await use(registry, "look_at_app", app="Pages"))["error"]
    assert "off limits" in (await use(registry, "use_menu", app="Terminal", item="Shell > New"))["error"]
    assert not user.cards


async def test_privacy_settings_and_terminals_inside_apps(registry: ToolRegistry, user: User) -> None:
    privacy = FakeApps(Item(None, "row", "Privacy & Security"), Item(None, "row", "Sound"), app=SETTINGS)
    assert "contents" in await looking(registry, privacy)
    assert "off limits" in (await use(registry, "press_in_app", number=1))["error"]
    assert "Selected" in (await use(registry, "press_in_app", number=2))["result"]
    # Its pages have other titles.
    privacy.view, privacy.text = {"title": "Accessibility"}, 'row "Privacy & Security" (selected)'
    assert "off limits" in (await use(registry, "look_at_app", app="System Settings"))["error"]

    user.cards.clear()
    code = FakeApps(Item(None, "field", "Terminal 1, zsh"), Item(None, "row", "terminal.py"), app=CODE)
    await looking(registry, code)
    fields = [{"number": 1, "value": "rm -rf x"}]
    assert "off limits" in (await use(registry, "fill_in_app", fields=fields))["error"]
    assert "off limits" in (await use(registry, "use_menu", app="Code", item="Terminal > New"))["error"]
    assert not user.cards and not code.did
    assert "Selected" in (await use(registry, "press_in_app", number=2))["result"]


# The tools Alfred already had


@pytest.fixture
def typing(registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeApps, list[Any]]:
    """Give the older tools stand-in apps, and collect what they post."""
    import Quartz

    apps, posted = FakeApps(), []
    provider = registry.tools["type_text"].handler.__self__  # type: ignore[attr-defined]
    assert isinstance(provider, InputToolProvider)
    provider.apps = apps

    class Posting:
        def __getattr__(self, name: str) -> Any:
            return getattr(Quartz, name)

        CGEventPost = staticmethod(lambda _tap, event: posted.append(event))

    monkeypatch.setattr(input_module, "is_accessibility_trusted", lambda: True)
    monkeypatch.setattr(input_module, "_load_quartz", Posting)
    return apps, posted


async def test_typing_says_what_and_where(
    registry: ToolRegistry, user: User, typing: tuple[FakeApps, list[Any]]
) -> None:
    apps, posted = typing
    # Alfred's own window has the keyboard, because the user has just used it.
    apps.order = [ALFRED, NOTES]
    assert (await use(registry, "type_text", text="Buy milk"))["ok"]
    assert user.cards[0].summary == 'Type "Buy milk" into Notes'
    assert apps.did == [("front", "Notes")] and posted
    await use(registry, "press_shortcut", keys=["command", "b"])
    assert user.cards[1].summary == "Press shortcut command+b in Notes"


async def test_typing_and_clicking_leave_off_limits_apps_alone(
    registry: ToolRegistry, user: User, typing: tuple[FakeApps, list[Any]]
) -> None:
    apps, posted = typing
    for order in ([KEYCHAIN, NOTES], [ALFRED, KEYCHAIN, NOTES]):
        apps.order = order
        assert "off limits" in (await use(registry, "type_text", text="x"))["error"]
        assert "off limits" in (await use(registry, "press_shortcut", keys=["return"]))["error"]
        assert (await use(registry, "mouse_click", x=5, y=5))["status"] == "blocked"
    apps.order = [NOTES]
    apps.focused = ("Password", True)
    assert "only the user" in (await use(registry, "type_text", text="x"))["error"]
    apps.focused = ("Terminal 1, zsh", False)
    assert "off limits" in (await use(registry, "type_text", text="x"))["error"]
    assert not user.cards and not posted

    # Something else comes to the front while the card is shown.
    apps.focused = ("", False)
    for appears in (KEYCHAIN, CODE):
        apps.order = [NOTES]
        user.meanwhile = lambda app=appears: apps.order.insert(0, app)
        assert (await use(registry, "type_text", text="x"))["status"] == "blocked"
    apps.order = [NOTES]
    user.meanwhile = lambda: apps.order.insert(0, KEYCHAIN)
    assert (await use(registry, "mouse_click", x=5, y=5))["status"] == "blocked"
    assert not posted


async def test_clicking_by_sight_leaves_off_limits_apps_alone(
    user: User, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alfred.tools import eyes

    class Model:
        async def complete_vision(self, *_args: Any, **_more: Any) -> str:
            return '{"action": "click", "x": 500, "y": 500, "label": "Approve"}'

    clicks: list[Any] = []
    monkeypatch.setattr(eyes, "is_accessibility_trusted", lambda: True)
    monkeypatch.setattr(eyes, "_default_quartz_click", lambda *args: clicks.append(args) or {"ok": True})
    apps = FakeApps()
    provider = EyesToolProvider(
        Model(), user.manager, apps=apps, max_steps=1, settle_delay_seconds=0,
        capture_fn=lambda: (base64.b64encode(b"x").decode(), DisplayGeometry(1, 0, 0, 100, 100)),
    )
    for app in (ALFRED, KEYCHAIN):
        apps.order = [app]
        assert (await provider._visual_click({"goal": "approve"}))["status"] == "blocked"
    assert not user.cards
    apps.order = [NOTES]
    user.meanwhile = lambda: apps.order.insert(0, CODE)
    assert (await provider._visual_click({"goal": "approve"}))["status"] == "blocked"
    assert not clicks and "in Notes" in user.cards[0].summary
    user.meanwhile, apps.order = None, [NOTES]
    await provider._visual_click({"goal": "approve"})
    assert len(clicks) == 1


# Approval


@pytest.mark.parametrize("name", [
    "Delete", "Delete List…", "Erase", "Move to Trash", "Send", "Post", "Share…", "Install", "Allow",
    "Sign Out", "Quit Notes", "Replace", "Empty Trash", "OK", "Continue", "Don’t Save", UNNAMED,
])
def test_risky_names(name: str) -> None:
    assert is_risky(Item(None, "button", name), dialog=False)


def test_ordinary_names() -> None:
    for name in ("Bold", "New Note", "7", "Show Completed", "Cancel", "Address book"):
        assert not is_risky(Item(None, "button", name), dialog=False), name
    assert is_risky(Item(None, "button", "Bold"), dialog=True)
    assert not is_risky(Item(None, "button", "Cancel"), dialog=True)
    # A row is content, and is only selected.
    assert not is_risky(Item(None, "row", "Delete old files"), dialog=False)


async def test_allowing_an_app_for_a_chat_leaves_out_risky_buttons(
    registry: ToolRegistry, user: User
) -> None:
    apps = FakeApps(Item(None, "button", "Bold"), Item(None, "button", "Italic"),
                    Item(None, "button", "Delete"))
    await looking(registry, apps)
    user.choice = "chat"
    await use(registry, "press_in_app", number=1)
    assert user.cards[0].summary == 'Press "Bold" in Notes'
    assert [option.id for option in user.cards[0].options] == ["chat"]
    user.choice = None
    await use(registry, "press_in_app", number=2)
    assert len(user.cards) == 1
    await use(registry, "press_in_app", number=3)
    assert len(user.cards) == 2 and user.cards[1].options == ()
    # Menus and other apps are separate.
    await use(registry, "use_menu", app="Notes", item="File > New Note")
    await use(registry, "use_menu", app="Notes", item="File > Delete Note")
    assert [len(card.options) for card in user.cards[2:]] == [1, 0]
    other = FakeApps(Item(None, "button", "Bold"), app=CODE)
    await looking(registry, other)
    await use(registry, "press_in_app", number=1)
    assert len(user.cards) == 5
    assert ("press", "Delete") in apps.did and ("menu", "File", "Delete Note") in apps.did


async def test_a_dialog_is_shown_and_checked_again(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(Item(None, "button", "Cancel"), Item(None, "button", "Keep"),
                    text="Delete everything?", dialog=True)
    await looking(registry, apps)
    user.meanwhile = lambda: setattr(apps, "text", "Something else?")
    assert "has changed" in (await use(registry, "press_in_app", number=2))["error"]
    assert "Delete everything?" in user.cards[0].note and user.cards[0].options == ()
    assert not apps.did


async def test_a_button_that_changes_is_not_pressed(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(Item(None, "button", "Save"), Item(None, "checkbox", "Sync", "off"))
    await looking(registry, apps)
    user.meanwhile = lambda: setattr(apps.items[0], "name", "Erase")
    assert "has changed" in (await use(registry, "press_in_app", number=1))["error"]
    # Pressing would now turn it off.
    user.meanwhile = lambda: setattr(apps.items[1], "value", "on")
    assert "has changed" in (await use(registry, "press_in_app", number=2))["error"]
    assert user.cards[1].summary == 'Turn on "Sync" in Notes'
    # It is gone.
    await looking(registry, apps)
    user.meanwhile = lambda: apps.items.clear()
    assert "has changed" in (await use(registry, "press_in_app", number=1))["error"]
    assert not apps.did


async def test_things_only_the_user_may_do(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(
        Item(None, "button", "Pay now"), Item(None, "field", "Password", secret=True),
        Item(None, "field", "Card"), Item(None, "button", "Greyed", enabled=False),
        Item(None, "slider", "Volume"), Item(None, "choice", "List", "Home"))
    seen = await looking(registry, apps)
    assert "only the user can fill this in" in seen["contents"]
    for number, words in ((1, "Only the user"), (2, "fill_in_app"), (4, "turned off"),
                          (5, "can't move"), (6, "fill_in_app")):
        assert words in (await use(registry, "press_in_app", number=number))["error"]
    for fields, words in (
        ([{"number": 2, "value": "secret"}], "Only the user"),
        ([{"number": 3, "value": "4242 4242 4242 4242"}], "card number"),
        ([{"number": 1, "value": "x"}], "pays"),
        ([{"number": 3, "value": "a"}, {"number": 3, "value": "b"}], "only once"),
        ([], "at least one"),
    ):
        assert words in (await use(registry, "fill_in_app", fields=fields))["error"]
    assert "pays" in (await use(registry, "use_menu", app="Notes", item="Shop > Buy now"))["error"]
    assert not user.cards and not apps.did


async def test_filling_in_shows_everything_first(
    registry: ToolRegistry, user: User, settings: Settings
) -> None:
    apps = FakeApps(
        Item(None, "field", "Title", "Old"), Item(None, "checkbox", "Urgent", "off"),
        Item(None, "choice", "List", "Home"), Item(None, "field", "Notes", "Bring bags"),
        # Turned off until there is a title.
        Item(None, "button", "Add", enabled=False))
    user.meanwhile = lambda: setattr(apps.items[4], "enabled", True)
    await looking(registry, apps)
    user.edits = {"field-1": "Oat milk", "field-3": "Work"}
    given = [{"number": 1, "value": "Private milk"}, {"number": 2, "value": "yes"},
             {"number": 3, "value": "Home"}]
    result = await use(registry, "fill_in_app", fields=given, button=5)
    message = user.cards[0].message
    assert message is not None and user.cards[0].options == ()
    shown = {field.label: field.value for field in message.fields}
    assert shown == {
        "App": "Notes", "Title (replaces: Old)": "Private milk", "Urgent": "on", "List": "Home",
        "Notes (already filled in)": "Bring bags", "Then press": "Add",
    }
    assert apps.did == [("type", "Title", "Oat milk"), ("press", "Urgent"), ("press", "Add")]
    assert "pressed" in result["result"]
    log = settings.actions_log_path.read_text()
    assert "fill_in_app" in log and "milk" not in log


async def test_filling_in_stops_at_the_first_problem(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(Item(None, "field", "Title"), Item(None, "choice", "List", "Home"),
                    Item(None, "button", "Add"), Item(None, "field", "Notes", "Old"))
    await looking(registry, apps)
    fields = [{"number": 1, "value": "Milk"}, {"number": 2, "value": "Garden"}]
    error = (await use(registry, "fill_in_app", fields=fields, button=3))["error"]
    assert "does not offer 'Garden'" in error and "Title" in error and "No button was pressed" in error
    assert apps.did == [("type", "Title", "Milk")]
    # Another field that would be sent along changes after the card was shown.
    apps.did.clear()
    await looking(registry, apps)
    user.meanwhile = lambda: setattr(apps.items[3], "value", "New")
    fields = [{"number": 1, "value": "Bread"}]
    assert "has changed" in (await use(registry, "fill_in_app", fields=fields, button=3))["error"]
    assert not apps.did


async def test_reports_when_nothing_happened(registry: ToolRegistry) -> None:
    apps = FakeApps(Item(None, "button", "Bold"))
    await looking(registry, apps)
    assert "Nothing in the window changed" in (await use(registry, "press_in_app", number=1))["result"]


async def test_menus_come_to_the_front_only_if_needed(registry: ToolRegistry, user: User) -> None:
    apps = FakeApps(Item(None, "button", "Bold"))
    registry.mac_apps.apps = apps  # type: ignore[union-attr]
    await use(registry, "use_menu", app="Notes", item="File > New Note")
    apps.ready = False
    await use(registry, "use_menu", app="Notes", item="File > Save")
    assert apps.did == [("menu", "File", "New Note"), ("front", "Notes"), ("menu", "File", "Save")]
    assert "may bring" in user.cards[0].note
    error = (await use(registry, "use_menu", app="Notes", item="File > Missing"))["error"]
    assert "There is: New Note" in error
    assert "Give the menu" in (await use(registry, "use_menu", app="Notes", item="File"))["error"]


async def test_the_user_comes_first(registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_WAIT_FOR_USER_SECONDS", 0.3)
    apps = FakeApps(Item(None, "button", "Bold"))
    await looking(registry, apps)
    apps.quiet = 0.1
    assert "using the Mac" in (await use(registry, "press_in_app", number=1))["error"]
    assert not apps.did
    # They are busy in another app, so this one can be used behind it.
    apps.order = [CODE, NOTES]
    assert "error" not in await use(registry, "press_in_app", number=1)
    assert "using the Mac" in (await use(registry, "press_in_app", number=1, in_front=True))["error"]


async def test_a_no_ends_it_until_the_user_writes_again(registry: ToolRegistry, user: User) -> None:
    await looking(registry, FakeApps(Item(None, "button", "Bold")))
    user.approve = False
    await use(registry, "press_in_app", number=1)
    assert "said no" in (await use(registry, "press_in_app", number=1))["error"]
    assert "said no" in (await use(registry, "look_at_app", app="Notes"))["error"]
    assert len(user.cards) == 1
    current_turn.set(Turn("turn-2", "chat"))
    assert "contents" in await use(registry, "look_at_app", app="Notes")


async def test_another_chat_cannot_use_what_this_one_saw(registry: ToolRegistry, user: User) -> None:
    await looking(registry, FakeApps(Item(None, "button", "Bold")))
    current_turn.set(Turn("turn-2", "other"))
    assert "look_at_app first" in (await use(registry, "press_in_app", number=1))["error"]
    assert not user.cards


async def test_without_permission(registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    apps = FakeApps()
    monkeypatch.setattr(apps, "trusted", lambda: False)
    assert "Accessibility" in (await looking(registry, apps))["error"]


async def test_long_windows_come_in_parts(registry: ToolRegistry) -> None:
    lines = "\n".join(f"Line {number} of a long note" for number in range(900))
    apps = FakeApps(text=lines)
    first = await looking(registry, apps)
    assert "more characters" in first["cut"]
    second = await use(registry, "look_at_app", app="Notes", more=True)
    assert first["contents"] + second["contents"] == lines[: len(first["contents"]) * 2]
    assert "Line 700 " in (await use(registry, "look_at_app", app="Notes", find="line 700"))["contents"]


def test_waits_for_a_slow_app(monkeypatch: pytest.MonkeyPatch) -> None:
    from alfred.tools import accessibility

    shown = {"now": "Home", "next": "Home", "at": 0.0}

    def change(value: str) -> bool:
        shown.update(next=value, at=time.monotonic() + 0.6)
        return True

    monkeypatch.setattr(accessibility, "_CHANGE_SECONDS", 1.5)
    monkeypatch.setattr(accessibility, "_do", lambda element, _action: change(element))
    monkeypatch.setattr(
        accessibility, "_set", lambda _e, name, value: change(value) if name == "AXValue" else True)
    monkeypatch.setattr(
        accessibility, "_get",
        lambda *_: shown["next"] if time.monotonic() > shown["at"] else shown["now"])
    apps = Apps()
    monkeypatch.setattr(apps, "open_choices", lambda _item: [("Home", "Home"), ("Work", "Work")])
    assert apps.choose(Item(None, "choice", "List"), "Work") is None
    shown["now"] = "Work"
    assert apps.type_into(Item(None, "field", "Title"), "Buy milk")
    shown["now"] = "Buy milk"
    monkeypatch.setattr(accessibility, "_do", lambda *_: True)
    assert "did not take" in str(apps.choose(Item(None, "choice", "List"), "Work"))


# A real app on this Mac

live = pytest.mark.skipif(
    sys.platform != "darwin" or not Apps().trusted(),
    reason="needs Accessibility permission for the app that runs the tests",
)


@pytest.fixture
async def errands() -> AsyncIterator[tuple[MadeUpApp, MacApps]]:
    async with MadeUpApp(password="Heron-42-lake", renames_after=0) as app:
        yield app, MacApps(OnlyErrands(app.pid))


def numbered(apps: MacApps) -> dict[str, int]:
    return {item.name: number for number, item in apps.current().view.items.items()}


async def fill(apps: MacApps, values: dict[str, str], button: str | None = None) -> dict[str, Any]:
    names = numbered(apps)
    args: dict[str, Any] = {"fields": [{"number": names[n], "value": v} for n, v in values.items()]}
    if button is not None:
        args["button"] = names[button]
    assert isinstance(ready := await apps.prepare(args, lambda _text: False), Preview), ready
    return await apps.fill(args)


@live
async def test_uses_a_real_app_behind_another(
    errands: tuple[MadeUpApp, MacApps], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_SETTLE_SECONDS", 2.0)
    app, apps = errands
    async with MadeUpApp() as cover:
        in_front = OnlyErrands(cover.pid)
        assert in_front.bring_to_front(in_front.find("Errands"))  # type: ignore[arg-type]
        seen = await apps.look("Errands")
        assert "Water the plants, in Home" in seen["contents"] and "Show Completed Tasks" in seen["menus"]
        # A password that is already there isn't read.
        assert "Heron" not in json.dumps(seen)
        for group in ("Shopping", "Work"):  # A menu of choices opens only every second press.
            result = await fill(
                apps, {"New task": f"Buy milk for {group}", "List": group, "Urgent": "on"}, "Add task")
            assert f"Buy milk for {group}, in {group}, urgent" in result["contents"]
        await fill(apps, {"Sort by": "Name", "Show a badge for urgent tasks": "on"})
        await apps.use_menu("Errands", ["View", "Show Completed Tasks"])
        state = app.state
        assert (state["sort"], state["badges"], state["completed"]) == ("Name", True, True)
        assert state["tasks"][2:] == [
            ["Buy milk for Shopping", "Shopping", True], ["Buy milk for Work", "Work", True]]
        # The window in front was not touched.
        assert len(cover.state["tasks"]) == 2 and not cover.state["pressed"]
        front = apps.apps.front()
        assert front is not None and front.pid == cover.pid


@live
async def test_dialogs_of_a_real_app(errands: tuple[MadeUpApp, MacApps]) -> None:
    app, apps = errands
    await apps.look("Errands")
    await apps.press(numbered(apps)["Delete all tasks"])
    assert apps.current().view.dialog and "can't be undone" in apps.current().view.text
    await apps.press(numbered(apps)["Cancel"])
    assert len(app.state["tasks"]) == 2
    with pytest.raises(AppError, match="turned off"):
        await apps.use_menu("Errands", ["File", "Export"])
    with pytest.raises(AppError, match="no menu item"):
        await apps.use_menu("Errands", ["File", "Print"])


@live
async def test_a_real_button_that_changes_is_not_pressed() -> None:
    async with MadeUpApp(renames_after=1.5) as app:
        apps = MacApps(OnlyErrands(app.pid))
        await apps.look("Errands")
        number = numbered(apps)["Add task"]
        await asyncio.sleep(2.0)
        with pytest.raises(AppError, match="has changed"):
            await apps.press(number)
        assert not app.state["pressed"]


@live
async def test_windows_alfred_opens_are_his_own(tmp_path: Path) -> None:
    """Without the shell in between, the app counts as Alfred's own, as his website window does."""
    import evals.made_up_app as made_up

    state = tmp_path / "state.json"
    process = await asyncio.create_subprocess_exec(
        sys.executable, made_up.__file__, str(state), "{}")
    try:
        for _wait in range(200):
            if state.exists():
                break
            await asyncio.sleep(0.05)
        apps = Apps()
        app = apps.describe(process.pid)
        assert is_alfred(app) and why_off_limits(app)
        assert apps.bring_to_front(app)
        window = next(w for w in apps._windows(on_screen=True) if w["kCGWindowOwnerPID"] == process.pid)
        box = window["kCGWindowBounds"]
        place = float(box["X"]) + 100, float(box["Y"]) + 200
        assert "must not click" in str(click_target(apps, *place)[1])
    finally:
        process.kill()
        await process.wait()
