"""Using the user's other apps by their real buttons, fields and menus.

An app acts on a press at once, so approval comes first and some apps are off limits altogether.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, TypeVar

from alfred.tools.accessibility import UNNAMED, Apps, Item, View, clean
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, ApprovalScope
from alfred.tools.input import ACCESSIBILITY_ERROR
from alfred.tools.off_limits import (
    RunningApp,
    why_named_off_limits,
    why_off_limits,
    why_part_off_limits,
    why_window_off_limits,
)
from alfred.tools.outgoing import HIDDEN_RE, InvalidEdit, MessageField, OutgoingMessage
from alfred.tools.registry import Preview, Tool, current_turn
from alfred.tools.safety import SafetyGuard, SafetyTier
from alfred.tools.task_limit import TaskLimit
from alfred.tools.websites import _PAYS_RE, _around, _is_card_number, _line

T = TypeVar("T")

MAX_VIEW_CHARS = 9_000
_MAX_MENU_CHARS = 3_000
_MAX_DIALOG_CHARS = 600
_MAX_OTHER_FIELDS = 12
# How long an app gets to show what a press did.
_SETTLE_SECONDS = 2.0
# Alfred waits for a pause in the user's own clicks and typing before acting in front of them.
_QUIET_SECONDS = 1.0
_WAIT_FOR_USER_SECONDS = 15.0

# These ask every time, even in an app the user has allowed. Names in other languages are not known.
_RISKY_RE = re.compile(
    r"\b(?:delete|erase|remove|trash|bin|clear|empty|discard|don['’]t save|revert|reset|replace|"
    r"overwrite|restore|send|post|publish|share|submit|reply|forward|call|invite|upload|sync|"
    r"pay|buy|purchase|order|subscribe|donate|check ?out|transfer|install|uninstall|update|upgrade|"
    r"allow|grant|approve|accept|agree|authori[sz]e|trust|unlock|sign (?:in|out)|log (?:in|out)|"
    r"quit|restart|shut down|force|confirm|run|execute|open with|format|eject|unmount|block|leave|"
    r"merge|push|print|export|import|turn (?:on|off)|enable|disable|yes|ok|okay|continue|proceed)\b",
    re.IGNORECASE,
)
_HARMLESS_RE = re.compile(r"(?:cancel|close|close window|no|not now|back)", re.IGNORECASE)
_AFTER = (
    "If the window shows a problem, stop there and tell the user what it says. Don't try another "
    "way or another app unless they ask."
)


class AppError(Exception):
    """A step can't be done, for a reason the model can pass on."""


@dataclass
class _Seen:
    """What Alfred last saw in an app."""

    app: RunningApp
    view: View
    session_id: str | None
    shown: int = 0
    prepared: dict[str, Any] = field(default_factory=dict)


class MacApps:
    """Looks at and uses one app at a time for the chat that is using it."""

    def __init__(self, apps: Apps | None = None) -> None:
        self.apps = apps or Apps()
        self._limit = TaskLimit(
            "The user said no. Don't try again or look for another way. Say that nothing was "
            "changed, and ask what they want."
        )
        self._seen: _Seen | None = None
        # Apps can take seconds to answer. One at a time, so that steps can't overlap.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alfred-apps")

    async def _do(self, step: Callable[..., T], *args: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._worker, lambda: step(*args))

    def user_declined(self) -> None:
        self._limit.user_declined()

    # Checks made before the user is asked

    def may_act(self) -> str | None:
        if reason := self._limit.may_act():
            return reason
        return None if self.apps.trusted() else ACCESSIBILITY_ERROR

    def _find(self, name: str) -> RunningApp:
        app = self.apps.find(name)
        if app is None:
            raise AppError(
                why_named_off_limits(name)
                or f"{name} has no window open. Use open_app first, then look again."
            )
        if reason := why_off_limits(app):
            raise AppError(reason)
        return app

    def may_look(self, name: str) -> str | None:
        return self.may_act() or self._refusal(lambda: self._find(name))

    def may_press(self, number: int) -> str | None:
        """Return why something can't be pressed."""

        def check() -> None:
            seen = self.current()
            item = self.item(seen, number)
            self._check_item(seen.app, item)
            if item.kind == "field":
                raise AppError(f"[{number}] is a field. Use fill_in_app to type in it.")
            if item.kind == "choice":
                raise AppError(
                    f"[{number}] is a menu of choices. Use fill_in_app with the choice as its value."
                )
            if item.kind in ("slider", "stepper"):
                raise AppError(f"Alfred can't move a {item.kind}. Tell the user.")

        return self.may_act() or self._refusal(check)

    def may_use_menu(self, name: str, path: list[str]) -> str | None:
        def check() -> None:
            app = self._find(name)
            if len(path) < 2:
                raise AppError('Give the menu and the item, such as "File > New".')
            for part in path:
                if reason := why_part_off_limits(app, part):
                    raise AppError(reason)
                if _PAYS_RE.search(part):
                    raise AppError(f'"{part}" pays. Only the user can choose it. Stop and tell them.')

        return self.may_act() or self._refusal(check)

    @staticmethod
    def _refusal(check: Callable[[], Any]) -> str | None:
        try:
            check()
        except AppError as exc:
            return str(exc)
        return None

    @staticmethod
    def _check_item(app: RunningApp, item: Item, *, may_be_off: bool = False) -> None:
        if reason := why_part_off_limits(app, item.name, content=item.kind == "row"):
            raise AppError(reason)
        if item.kind not in ("link", "row") and _PAYS_RE.search(item.name):
            raise AppError(
                f'"{item.name}" pays or places an order. Only the user can press it. Stop and tell '
                "them what is left to do."
            )
        if not item.enabled and not may_be_off:
            raise AppError(f'"{item.name}" is turned off in the app now.')

    def current(self) -> _Seen:
        """Return what this chat last saw."""
        seen = self._seen
        if seen is None or seen.session_id != current_turn.get().session_id:
            raise AppError("Use look_at_app first.")
        return seen

    @staticmethod
    def item(seen: _Seen, number: int) -> Item:
        if number not in seen.view.items:
            raise AppError(f"There is no [{number}] in the window. Look at the app again.")
        return seen.view.items[number]

    # Looking

    def _check_view(self, app: RunningApp, view: View) -> None:
        if reason := why_window_off_limits(app, view.title, view.text):
            self._seen = None
            raise AppError(reason)

    async def _view(self, app: RunningApp) -> View:
        view = await self._do(self.apps.look, app)
        self._check_view(app, view)
        return view

    def _page(
        self, seen: _Seen, note: str = "", *, start: int = 0, menus: bool = False
    ) -> dict[str, Any]:
        """Lay out a window for the model."""
        part = seen.view.text[start : start + MAX_VIEW_CHARS]
        seen.shown = start + len(part)
        result: dict[str, Any] = {"result": note} if note else {}
        result |= {"app": seen.app.name, "window": seen.view.title[:200], "contents": part}
        if (left := len(seen.view.text) - seen.shown) > 0:
            result["cut"] = (
                f"{left} more characters follow. Use look_at_app with more or find to see them."
            )
        if not seen.view.text:
            result["contents"] = ""
            result["problem"] = (
                "This app shows no window, or doesn't describe what is in it. take_screenshot can "
                "show what is on the screen."
            )
        if menus:
            result["menus"] = "\n".join(seen.view.menus)[:_MAX_MENU_CHARS]
        return result

    async def look(self, name: str, find: str = "", more: bool = False) -> dict[str, Any]:
        """List an app's front window, or part of it."""
        app = self._find(name)
        session_id = current_turn.get().session_id
        before = self._seen
        view = await self._view(app)
        seen = self._seen = _Seen(app, view, session_id)
        if find:
            part = _around(view.text, find)
            return {"app": app.name, "contents": part or f"{find!r} is not in the window."}
        if more and before is not None and before.app == app and before.session_id == session_id:
            if before.shown >= len(view.text):
                return {"result": "That was the end of the window."}
            return self._page(seen, start=before.shown)
        return self._page(seen, menus=True)

    # Acting

    async def _wait_for_user(self, app: RunningApp, *, in_front: bool) -> None:
        """Let the user finish, if they are clicking or typing where Alfred is about to act."""
        end = time.monotonic() + _WAIT_FOR_USER_SECONDS
        while True:
            front = await self._do(self.apps.front)
            if not in_front and (front is None or front.pid != app.pid):
                return
            if await self._do(self.apps.quiet_for) >= _QUIET_SECONDS:
                return
            if time.monotonic() > end:
                raise AppError(
                    "Nothing was done, because the user is using the Mac right now. Stop, and let "
                    "them finish."
                )
            await asyncio.sleep(0.2)

    async def _still(self, item: Item, *, may_be_off: bool = False) -> Item:
        """Return an item as it is now, if it is what the user was asked about."""
        now = await self._do(self.apps.current, item)
        if now is None or (now.name, now.kind, now.value, now.secret) != (
            item.name, item.kind, item.value, item.secret
        ):
            raise AppError("Nothing was done. The window has changed since. Look at the app again.")
        if not now.enabled and not may_be_off:
            raise AppError(f'Nothing was done. "{item.name}" is turned off in the app now.')
        return now

    async def _same_dialog(self, seen: _Seen) -> None:
        """Check that a dialog still says what the user was shown."""
        if seen.view.dialog and (await self._view(seen.app)).text != seen.view.text:
            raise AppError("Nothing was done. The window has changed since. Look at the app again.")

    async def _bring_to_front(self, app: RunningApp) -> None:
        if not await self._do(self.apps.bring_to_front, app):
            raise AppError(f"{app.name} could not be brought to the front. Nothing was done.")

    async def _after(self, seen: _Seen, before: View, done: str) -> dict[str, Any]:
        """Wait for the window to change, and report what it shows."""
        end = time.monotonic() + _SETTLE_SECONDS
        await asyncio.sleep(0.3)
        view = await self._view(seen.app)
        while view.text == before.text and view.title == before.title and time.monotonic() < end:
            await asyncio.sleep(0.3)
            view = await self._view(seen.app)
        self._seen = after = _Seen(seen.app, view, seen.session_id)
        if view.text == before.text and view.title == before.title:
            note = (
                f"{done} Nothing in the window changed, so it may not have worked. Don't say that it "
                "did unless you can see it."
            )
        else:
            note = f"{done} Check the window for what really happened. {_AFTER}"
        return self._page(after, note)

    async def press(self, number: int, in_front: bool = False) -> dict[str, Any]:
        """Press one thing."""
        seen = self.current()
        item = self.item(seen, number)
        await self._wait_for_user(seen.app, in_front=in_front)
        await self._same_dialog(seen)
        await self._still(item)
        if in_front:
            await self._bring_to_front(seen.app)
        before = await self._view(seen.app)
        await self._do(self.apps.press, item)
        # What macOS says about a press is often wrong, so only the window counts.
        return await self._after(seen, before, "Selected." if item.kind == "row" else "Pressed.")

    async def use_menu(self, name: str, path: list[str]) -> dict[str, Any]:
        """Choose a menu item, bringing the app to the front if it is turned off until then."""
        app = self._find(name)
        found, offered = await self._do(self.apps.find_menu_item, app, path)
        if found is None:
            raise AppError(
                f"{app.name} has no menu item {' > '.join(path)}. There is: "
                f"{', '.join(offered)[:600] or 'nothing'}."
            )
        await self._wait_for_user(app, in_front=False)
        if not await self._do(self.apps.menu_ready, app, path):
            await self._wait_for_user(app, in_front=True)
            await self._bring_to_front(app)
            if not await self._do(self.apps.menu_ready, app, path):
                raise AppError(f'"{path[-1]}" is turned off in {app.name} now. Nothing was done.')
        before = await self._view(app)
        seen = _Seen(app, before, current_turn.get().session_id)
        await self._do(self.apps.use_menu, app, path)
        return await self._after(seen, before, f"Chose {' > '.join(path)}.")

    # Filling in

    async def prepare(self, args: dict[str, Any], secret: Callable[[str], bool]) -> Preview | str:
        """Work out what would be filled in, for the user to read and change."""
        try:
            return await self._prepare(args, secret)
        except AppError as exc:
            return str(exc)

    async def _prepare(self, args: dict[str, Any], secret: Callable[[str], bool]) -> Preview | str:
        seen = self.current()
        entries = args["fields"]
        button: int | None = args.get("button")
        numbers = [int(entry["number"]) for entry in entries]
        if not numbers:
            return "Give at least one field to fill in. To only press something, use press_in_app."
        if len(set(numbers)) != len(numbers):
            return "Each field can be filled in only once."
        filling: dict[int, str] = {}
        for number, entry in zip(numbers, entries, strict=True):
            item = self.item(seen, number)
            self._check_item(seen.app, item)
            await self._still(item)
            filling[number] = _fitting(item, number, str(entry["value"]))
        pressing = button is not None or bool(args.get("press_return"))
        if button is not None:
            item = self.item(seen, button)
            # Many buttons stay off until the fields are filled in.
            self._check_item(seen.app, item, may_be_off=True)
            if item.kind not in ("button", "menu", "link"):
                return f"[{button}] is a {item.kind}, not a button."
            await self._still(item, may_be_off=True)
        elif pressing and seen.view.items[numbers[-1]].kind != "field":
            return "Return can only be pressed in a field. Put a field last, or give a button."

        fields = [_line("app", "App", _place(seen))]
        if seen.view.dialog:
            fields.append(_line("says", "The window says", _spoken(seen.view)))
        for number, value in filling.items():
            fields.append(_field(number, seen.view.items[number], value))
        others: dict[int, str] = {}
        if pressing:
            # The button may use these too.
            for number, item in seen.view.items.items():
                if item.kind in ("field", "choice") and item.value and number not in filling:
                    others[number] = item.value
            for number in list(others)[:_MAX_OTHER_FIELDS]:
                name = seen.view.items[number].name
                fields.append(
                    _line(f"other-{number}", f"{name} (already filled in)", others[number][:300])
                )
            pressed = seen.view.items[button].name if button is not None else "Return"
            fields.append(_line("button", "Then press", pressed))
        warnings = []
        if args.get("press_return") and button is None:
            warnings.append(f"This brings {seen.app.name} to the front.")
        everything = "\n".join(filling.values())
        if secret(everything):
            warnings.append("This seems to contain a password, key or card number.")
        if HIDDEN_RE.search(everything):
            warnings.append("This contains hidden characters, so it may not read the way it looks.")
        message = OutgoingMessage(
            kind="form",
            title="Fill this in and press the button?" if button is not None else "Fill this in?",
            button="Fill in",
            headline=f"Fill in {len(filling)} field{'s' * (len(filling) != 1)} in {seen.app.name}",
            fields=fields,
            warnings=warnings,
        )
        seen.prepared = {"others": others, "asked_at": time.monotonic()}

        def edit(edits: dict[str, str]) -> dict[str, Any]:
            editable = {item.key for item in message.fields if item.editable}
            changed = dict(filling)
            for key, value in edits.items():
                if key not in editable:
                    raise InvalidEdit(f"{key} can't be changed here.")
                number = int(key.removeprefix("field-"))
                try:
                    changed[number] = _fitting(seen.view.items[number], number, value)
                except AppError as exc:
                    raise InvalidEdit(str(exc)) from exc
            return {**args, "fields": [{"number": n, "value": v} for n, v in changed.items()]}

        return Preview(message, edit)

    async def fill(self, args: dict[str, Any]) -> dict[str, Any]:
        """Do what the user approved, exactly as the card showed it."""
        seen = self.current()
        plan, seen.prepared = seen.prepared, {}
        if not plan:
            raise AppError("Nothing was done. Look at the app again.")
        self._limit.waited(time.monotonic() - plan["asked_at"])
        button: int | None = args.get("button")
        press_return = button is None and bool(args.get("press_return"))
        await self._wait_for_user(seen.app, in_front=press_return)
        await self._same_dialog(seen)
        entries = [(int(entry["number"]), str(entry["value"])) for entry in args["fields"]]
        for number in [*(number for number, _ in entries), *plan["others"]]:
            await self._still(self.item(seen, number))
        before = await self._view(seen.app)
        done: list[str] = []
        for number, value in entries:
            item = self.item(seen, number)
            if problem := await self._fill_one(item, value):
                raise AppError(
                    f'"{item.name}" {problem}. Filled in before that: {", ".join(done) or "nothing"}. '
                    f"No button was pressed. {_AFTER}"
                )
            done.append(item.name)
        if button is not None:
            target = self.item(seen, button)
            now = await self._do(self.apps.current, target)
            if now is None or now.name != target.name or not now.enabled:
                raise AppError(
                    f'The fields are filled in, but "{target.name}" has changed or is turned off, '
                    "so it was not pressed. Look at the app again."
                )
            await self._do(self.apps.press, target)
            return await self._after(seen, before, f'Filled in, and pressed "{target.name}".')
        if press_return:
            await self._bring_to_front(seen.app)
            if not await self._do(self.apps.press_return, seen.app, self.item(seen, entries[-1][0])):
                raise AppError("The fields are filled in, but Return could not be pressed there.")
            return await self._after(seen, before, "Filled in, and pressed Return.")
        return await self._after(seen, before, "Filled in. No button was pressed.")

    async def _fill_one(self, item: Item, value: str) -> str | None:
        """Fill in one field, and return what went wrong, if anything."""
        if item.kind == "choice":
            return await self._do(self.apps.choose, item, value)
        if item.kind in ("checkbox", "option"):
            if item.value == value:
                return None
            await self._do(self.apps.press, item)
            for _wait in range(30):
                now = await self._do(self.apps.current, item)
                if now is not None and now.value == value:
                    return None
                await asyncio.sleep(0.1)
            return f"could not be turned {value}"
        if await self._do(self.apps.type_into, item, value):
            return None
        return "did not take the text"


def _fitting(item: Item, number: int, value: str) -> str:
    """Return the value as the app takes it, or raise if it can't be used."""
    if item.secret:
        raise AppError(
            f'Only the user can fill in "{item.name}". Leave it out, fill in the rest, and tell them.'
        )
    if item.kind in ("checkbox", "option"):
        if (given := value.strip().lower()) in ("on", "true", "yes", "checked", "ticked"):
            return "on"
        if given in ("off", "false", "no", "unchecked", "unticked") and item.kind == "checkbox":
            return "off"
        raise AppError(f'"{item.name}" takes only on{" or off" * (item.kind == "checkbox")}.')
    if item.kind not in ("field", "choice"):
        raise AppError(f"[{number}] is a {item.kind}, not a field. Use press_in_app for it.")
    if _is_card_number(value):
        raise AppError("That looks like a card number. Only the user can type one.")
    return value


def _field(number: int, item: Item, value: str) -> MessageField:
    switch = item.kind == "checkbox"
    was = f" (replaces: {clean(item.value)[:200]})" if item.kind == "field" and item.value else ""
    return MessageField(
        key=f"field-{number}",
        label=f"{item.name}{was}",
        kind="text" if "\n" in value or len(value) > 80 else "line",
        value=value,
        # Turning one option off would need another turned on.
        editable=item.kind != "option",
        options=["on", "off"] if switch else [],
    )


def _place(seen: _Seen) -> str:
    title = seen.view.title
    return f"{seen.app.name}, {title[:120]}" if title and title != seen.app.name else seen.app.name


def _spoken(view: View) -> str:
    """Return what a dialog says, without its buttons."""
    lines = [re.sub(r"^\[\d+\] ", "", line) for line in view.text.split("\n")]
    kept = [line for line in lines if not re.match(r'(?:button|row) "', line)]
    return " / ".join(kept)[:_MAX_DIALOG_CHARS]


def _path(text: str) -> list[str]:
    return [part for part in (clean(part) for part in re.split(r"[>→▸]", text)) if part]


_NUMBER = {"type": "integer", "description": "The number in [brackets] from the latest view of the app."}


class MacAppToolProvider:
    """Provides the tools for using other apps."""

    def __init__(self, mac_apps: MacApps, guard: SafetyGuard) -> None:
        self.mac_apps = mac_apps
        self.guard = guard

    def get_tools(self) -> list[Tool]:
        apps = self.mac_apps
        common: dict[str, Any] = {
            "data_labels": PRIVATE_AND_UNTRUSTED,
            # The window will have changed by the next turn.
            "keep_result": False,
            "live_view": True,
        }
        return [
            Tool(
                name="look_at_app",
                description=(
                    "See what an open Mac app's front window shows, as text, with a number like "
                    "[12] on each button, field and row, and the app's menus. Use this to do "
                    "something in an app, or to read it. It is more exact than take_screenshot. Not "
                    "for websites, or for mail, calendar, files and reminders that another tool "
                    "handles."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "app": {"type": "string", "description": "The app's name, such as Notes."},
                        "find": {
                            "type": "string",
                            "description": "Only show the parts around this text.",
                        },
                        "more": {
                            "type": "boolean",
                            "description": "Show what follows the part last shown.",
                        },
                    },
                    "required": ["app"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=lambda args: self._run(
                    apps.look(args["app"], str(args.get("find") or ""), bool(args.get("more")))
                ),
                pre_check=lambda args: apps.may_look(args["app"]),
                summary_builder=lambda args: f"Look at {args.get('app', '')}",
                **common,
            ),
            Tool(
                name="press_in_app",
                description=(
                    "Press a numbered button, tab, checkbox or option in the app last looked at, or "
                    "select a row, and return the window afterwards. It takes effect at once."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "number": _NUMBER,
                        "in_front": {
                            "type": "boolean",
                            "description": (
                                "Bring the app to the front first. Only if pressing did nothing "
                                "without it."
                            ),
                        },
                    },
                    "required": ["number"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda args: self._run(
                    apps.press(args["number"], bool(args.get("in_front")))
                ),
                pre_check=lambda args: apps.may_press(args["number"]),
                approval_scope=self._press_scope,
                approval_note=self._press_note,
                on_denied=apps.user_declined,
                summary_builder=self._press_summary,
                **common,
            ),
            Tool(
                name="fill_in_app",
                description=(
                    "Fill in fields, choices and checkboxes in the app last looked at, then "
                    "optionally press one button, all in one step. Replaces what a field holds. The "
                    "user is shown everything and decides, so don't ask them first. Use only details "
                    "the user gave. Passwords, codes and card details are for the user to type."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "fields": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "number": _NUMBER,
                                    "value": {
                                        "type": "string",
                                        "description": (
                                            "Text, the exact choice, or on or off for a checkbox."
                                        ),
                                    },
                                },
                                "required": ["number", "value"],
                            },
                        },
                        "button": {
                            **_NUMBER,
                            "description": "The number of the button to press afterwards.",
                        },
                        "press_return": {
                            "type": "boolean",
                            "description": "Press Return in the last field instead of a button.",
                        },
                    },
                    "required": ["fields"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda args: self._run(apps.fill(args)),
                pre_check=lambda _args: apps.may_act(),
                preview=lambda args: apps.prepare(
                    args, lambda text: self.guard.redact_text(text) != text
                ),
                on_denied=apps.user_declined,
                # What is typed stays out of the log.
                log_args=lambda args: {
                    "fields": [
                        entry.get("number") if isinstance(entry, dict) else None
                        for entry in args.get("fields") or []
                    ],
                    "button": args.get("button"),
                },
                summary_builder=lambda _args: f"Fill in fields in {self._name()}",
                **common,
            ),
            Tool(
                name="use_menu",
                description=(
                    "Choose an item from an open Mac app's menus at the top of the screen, and "
                    "return its window afterwards. look_at_app lists the menus."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "app": {"type": "string", "description": "The app's name, such as Notes."},
                        "item": {
                            "type": "string",
                            "description": 'The menu, then the item, such as "File > New Note".',
                        },
                    },
                    "required": ["app", "item"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=lambda args: self._run(apps.use_menu(args["app"], _path(args["item"]))),
                pre_check=lambda args: apps.may_use_menu(args["app"], _path(args["item"])),
                approval_scope=self._menu_scope,
                approval_note="This may bring the app to the front.",
                on_denied=apps.user_declined,
                summary_builder=lambda args: (
                    f"Choose {' > '.join(_path(args['item']))} in {self._menu_app(args)}"
                ),
                **common,
            ),
        ]

    async def _run(self, step: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await step
        except AppError as exc:
            return {"error": str(exc)}

    def _name(self) -> str:
        try:
            return self.mac_apps.current().app.name
        except AppError:
            return "an app"

    def _menu_app(self, args: dict[str, Any]) -> str:
        app = self.mac_apps.apps.find(args["app"])
        return app.name if app is not None else str(args["app"])

    def _press_scope(self, args: dict[str, Any]) -> ApprovalScope | None:
        seen = self.mac_apps.current()
        item = self.mac_apps.item(seen, args["number"])
        if is_risky(item, dialog=seen.view.dialog):
            return None
        return _scope(seen.app, "press buttons and select things")

    def _menu_scope(self, args: dict[str, Any]) -> ApprovalScope | None:
        app = self.mac_apps.apps.find(args["app"])
        if app is None or any(_RISKY_RE.search(part) for part in _path(args["item"])[1:]):
            return None
        return _scope(app, "choose menu items")

    def _press_note(self, args: dict[str, Any]) -> str:
        try:
            seen = self.mac_apps.current()
        except AppError:
            return ""
        notes = []
        if seen.view.dialog and (said := _spoken(seen.view)):
            notes.append(f"The window says: {said}")
        if args.get("in_front"):
            notes.append(f"This brings {seen.app.name} to the front.")
        return " ".join(notes)

    def _press_summary(self, args: dict[str, Any]) -> str:
        seen = self.mac_apps.current()
        item = seen.view.items.get(int(args["number"]))
        name = item.name if item is not None else str(args["number"])
        if item is not None and item.kind == "row":
            return f'Select "{name}" in {_place(seen)}'
        if item is not None and item.kind == "checkbox":
            return f'Turn {"off" if item.value == "on" else "on"} "{name}" in {_place(seen)}'
        return f'Press "{name}" in {_place(seen)}'


def is_risky(item: Item, *, dialog: bool) -> bool:
    """Return whether pressing something has to be approved each time."""
    if item.kind == "row" or _HARMLESS_RE.fullmatch(item.name):
        return False
    # In a dialog, any button may mean anything.
    return dialog or item.name == UNNAMED or bool(_RISKY_RE.search(item.name))


def _scope(app: RunningApp, what: str) -> ApprovalScope:
    return ApprovalScope(
        "app",
        app.bundle or f"{app.name} {app.pid}",
        f"{what} in {app.name}, except ones such as Delete or Send",
        chat_only=True,
    )
