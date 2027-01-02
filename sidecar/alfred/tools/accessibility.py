"""Reading and using other apps through macOS's accessibility functions.

Everything here waits for the other app, so call it from a thread. macOS's own answer about whether
something worked is often wrong, so callers look at the app again instead of trusting it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from alfred.tools.off_limits import RunningApp

MAX_ELEMENTS = 3_000
LOOK_SECONDS = 8.0
# An app that doesn't answer in this time is treated as not responding.
_ANSWER_SECONDS = 2.0
# How long an app gets to show a new value.
_CHANGE_SECONDS = 3.0
_MAX_DEPTH = 60
_KINDS = {
    "AXButton": "button", "AXTextField": "field", "AXTextArea": "field", "AXSearchField": "field",
    "AXComboBox": "field", "AXCheckBox": "checkbox", "AXSwitch": "checkbox",
    "AXRadioButton": "option", "AXTab": "option", "AXPopUpButton": "choice", "AXMenuButton": "menu",
    "AXLink": "link", "AXDisclosureTriangle": "button", "AXRow": "row", "AXSlider": "slider",
    "AXIncrementor": "stepper", "AXMenuItem": "menu item",
}
# What is inside these is part of their name.
_WHOLE = frozenset({"button", "link", "checkbox", "option", "choice", "field", "slider"})
_WINDOW_BUTTONS = {
    "AXCloseButton": "Close window", "AXMinimizeButton": "Minimize window",
    "AXZoomButton": "Zoom window", "AXFullScreenButton": "Full screen",
}
_READ = [
    "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXEnabled",
    "AXPlaceholderValue", "AXHelp", "AXChildren", "AXSelected", "AXIdentifier",
]
UNNAMED = "(no name)"


@dataclass
class Item:
    """One thing in a window that can be used."""

    element: Any
    kind: str
    name: str
    value: str = ""
    # A password field, which is never read or filled in.
    secret: bool = False
    enabled: bool = True


@dataclass
class View:
    """What an app's front window shows."""

    title: str = ""
    text: str = ""
    items: dict[int, Item] = field(default_factory=dict)
    menus: list[str] = field(default_factory=list)
    # Whether this is a dialog, where "OK" means whatever the text says.
    dialog: bool = False


def _ax() -> Any:
    import ApplicationServices

    return ApplicationServices


def _quartz() -> Any:
    import Quartz

    return Quartz


def clean(text: Any) -> str:
    return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""


def _get(element: Any, name: str) -> Any:
    error, value = _ax().AXUIElementCopyAttributeValue(element, name, None)
    return value if error == 0 else None


def _children(element: Any) -> list[Any]:
    return list(_get(element, "AXChildren") or [])


def _read(element: Any) -> dict[str, Any]:
    error, values = _ax().AXUIElementCopyMultipleAttributeValues(element, _READ, 0, None)
    if error != 0 or values is None:
        return {}
    return dict(zip(_READ, values, strict=True))


def _actions(element: Any) -> list[str]:
    error, names = _ax().AXUIElementCopyActionNames(element, None)
    return list(names or []) if error == 0 else []


def _do(element: Any, action: str) -> bool:
    return bool(_ax().AXUIElementPerformAction(element, action) == 0)


def _set(element: Any, name: str, value: Any) -> bool:
    return bool(_ax().AXUIElementSetAttributeValue(element, name, value) == 0)


def _text_inside(element: Any, depth: int = 5) -> str:
    """Return the first text in something without a name of its own, such as a row."""
    for child in _children(element)[:12]:
        found = _read(child)
        role = found.get("AXRole")
        if role in ("AXStaticText", "AXTextField") and found.get("AXSubrole") != "AXSecureTextField":
            if text := clean(found.get("AXValue")) or clean(found.get("AXDescription")):
                return text
        if text := clean(found.get("AXTitle")) or (
            clean(found.get("AXDescription")) if role in ("AXButton", "AXCell", "AXGroup") else ""
        ):
            return text
        if depth and (text := _text_inside(child, depth - 1)):
            return text
    return ""


class Apps:
    """Finds, reads and uses open apps."""

    def __init__(self) -> None:
        self._woken: set[int] = set()
        # When Alfred last made a key press himself.
        self._own_input = 0.0

    def trusted(self) -> bool:
        return bool(_ax().AXIsProcessTrusted())

    # Finding apps. AppKit's own list only updates in programs with a window, so this asks
    # about windows instead.

    def _windows(self, *, on_screen: bool = False) -> list[dict[str, Any]]:
        quartz = _quartz()
        option = (
            quartz.kCGWindowListOptionOnScreenOnly if on_screen else quartz.kCGWindowListOptionAll
        )
        return list(quartz.CGWindowListCopyWindowInfo(option, quartz.kCGNullWindowID) or [])

    def describe(self, pid: int, name: str = "") -> RunningApp:
        """Return what macOS knows about a process."""
        import AppKit

        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        bundle = str(app.bundleIdentifier() or "") if app is not None else ""
        shown = str(app.localizedName() or "") if app is not None else ""
        return RunningApp(pid, name or shown or "This app", bundle, _parent(pid))

    def find(self, name: str) -> RunningApp | None:
        """Return the open app with this name."""
        wanted = clean(name).casefold().removesuffix(".app")
        owners: dict[int, str] = {}
        for window in self._windows():
            if int(window.get("kCGWindowLayer", 0)) == 0:
                owners[int(window["kCGWindowOwnerPID"])] = clean(window.get("kCGWindowOwnerName"))
        for pid, owner in owners.items():
            if wanted and owner.casefold() == wanted:
                return self.describe(pid, owner)
        # Some are named differently in the Applications folder, such as "Visual Studio Code".
        word = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
        partly = None
        for pid, owner in owners.items():
            names = [owner.casefold(), *(shown.casefold() for shown in _other_names(pid))]
            if wanted and wanted in names:
                return self.describe(pid, owner)
            if wanted and partly is None and any(word.search(shown) for shown in names):
                partly = self.describe(pid, owner)
        return partly

    def front(self, skip: Callable[[RunningApp], bool] | None = None) -> RunningApp | None:
        """Return the app that has the keyboard, or the next one if that is to be skipped."""
        ax = _ax()
        everything = ax.AXUIElementCreateSystemWide()
        # Applies to every app.
        ax.AXUIElementSetMessagingTimeout(everything, _ANSWER_SECONDS)
        app = _get(everything, "AXFocusedApplication")
        if app is not None:
            error, pid = ax.AXUIElementGetPid(app, None)
            if error == 0:
                front = self.describe(int(pid))
                if skip is None or not skip(front):
                    return front
        for window in self._windows(on_screen=True):
            if int(window.get("kCGWindowLayer", -1)) == 0:
                front = self.describe(int(window["kCGWindowOwnerPID"]))
                if skip is None or not skip(front):
                    return front
        return None

    def at(self, x: float, y: float) -> list[RunningApp]:
        """Return the apps with a window at a point, from the top down to the first normal one."""
        found = []
        for window in self._windows(on_screen=True):
            box = window.get("kCGWindowBounds") or {}
            left, top = float(box.get("X", 0)), float(box.get("Y", 0))
            inside = left <= x < left + float(box.get("Width", 0)) and (
                top <= y < top + float(box.get("Height", 0))
            )
            layer = int(window.get("kCGWindowLayer", 0))
            # The desktop is below 0.
            if inside and layer >= 0 and float(window.get("kCGWindowAlpha", 1)) > 0:
                name = clean(window.get("kCGWindowOwnerName"))
                found.append(self.describe(int(window["kCGWindowOwnerPID"]), name))
                if layer == 0:
                    break
        return found

    def focused_name(self, app: RunningApp) -> tuple[str, bool]:
        """Return the name of the field with the keyboard, and whether it is for a password."""
        element = _get(self._root(app), "AXFocusedUIElement")
        if element is None:
            return "", False
        found = _read(element)
        return self._name(found, element), found.get("AXSubrole") == "AXSecureTextField"

    def quiet_for(self) -> float:
        """Return the seconds since the user last clicked or typed, leaving out Alfred's own keys."""
        quartz = _quartz()
        ages = [
            quartz.CGEventSourceSecondsSinceLastEventType(
                quartz.kCGEventSourceStateCombinedSessionState, kind
            )
            for kind in (quartz.kCGEventKeyDown, quartz.kCGEventLeftMouseDown)
        ]
        quiet = float(min(ages))
        own = time.monotonic() - self._own_input
        return 1e6 if abs(quiet - own) < 0.3 else quiet

    # Reading

    def _root(self, app: RunningApp) -> Any:
        ax = _ax()
        root = ax.AXUIElementCreateApplication(app.pid)
        ax.AXUIElementSetMessagingTimeout(root, _ANSWER_SECONDS)
        return root

    def _window(self, app: RunningApp) -> tuple[Any, bool]:
        """Return the front window, or the dialog on top of it."""
        root = self._root(app)
        window = _get(root, "AXFocusedWindow") or _get(root, "AXMainWindow")
        if window is None:
            window = next(iter(_get(root, "AXWindows") or []), None)
        if window is None:
            return None, False
        sheet = next((c for c in _children(window) if _get(c, "AXRole") == "AXSheet"), None)
        if sheet is not None:
            return sheet, True
        return window, _get(window, "AXSubrole") in ("AXDialog", "AXSystemDialog")

    @staticmethod
    def _name(found: dict[str, Any], element: Any) -> str:
        name = (
            _WINDOW_BUTTONS.get(str(found.get("AXSubrole")))
            or clean(found.get("AXTitle"))
            or clean(found.get("AXDescription"))
        )
        if not name and (label := _get(element, "AXTitleUIElement")) is not None:
            name = clean(_get(label, "AXValue")) or clean(_get(label, "AXTitle"))
        name = name or clean(found.get("AXPlaceholderValue")) or clean(found.get("AXHelp"))
        if not name and found.get("AXRole") in ("AXRow", "AXButton"):
            name = _text_inside(element)
        return (name or UNNAMED).replace('"', "'")[:120]

    def look(self, app: RunningApp) -> View:
        """List the front window in reading order, with a number on everything that can be used."""
        window, dialog = self._window(app)
        view = self._list(window, dialog) if window is not None else View()
        if len(view.items) < 8 and app.pid not in self._woken:
            # Apps built with web technology describe themselves only once asked.
            self._woken.add(app.pid)
            if _set(self._root(app), "AXManualAccessibility", True):
                time.sleep(2.0)
                window, dialog = self._window(app)
                view = self._list(window, dialog) if window is not None else view
        view.menus = self._menus(app)
        return view

    def _list(self, window: Any, dialog: bool) -> View:
        view = View(title=clean(_get(window, "AXTitle")), dialog=dialog)
        lines: list[str] = []
        end = time.monotonic() + LOOK_SECONDS
        seen = 0

        def walk(element: Any, depth: int) -> None:
            nonlocal seen
            if seen >= MAX_ELEMENTS or time.monotonic() > end or depth > _MAX_DEPTH:
                return
            seen += 1
            found = _read(element)
            kind = _KINDS.get(str(found.get("AXRole")))
            if found.get("AXRole") == "AXStaticText":
                if text := clean(found.get("AXValue")) or clean(found.get("AXTitle")):
                    lines.append(text[:1_000])
            elif kind is not None:
                item = self._item(found, element, kind)
                number = len(view.items) + 1
                view.items[number] = item
                lines.append(f"[{number}] {_line(item, found)}")
                if kind in _WHOLE:
                    return
            children = found.get("AXChildren")
            # What macOS returns for a missing one can't be listed.
            for child in list(children) if hasattr(children, "objectAtIndex_") else ():
                walk(child, depth + 1)

        walk(window, 0)
        if seen >= MAX_ELEMENTS or time.monotonic() > end:
            lines.append("(The window has more than is listed here.)")
        view.text = "\n".join(lines)
        view.dialog = dialog or any(
            item.kind == "button" and item.name.casefold() == "cancel"
            for item in view.items.values()
        )
        return view

    def _item(self, found: dict[str, Any], element: Any, kind: str) -> Item:
        secret = found.get("AXSubrole") == "AXSecureTextField"
        value = found.get("AXValue")
        if secret:
            shown = ""
        elif kind in ("checkbox", "option"):
            shown = "on" if value in (1, True, "1") else "off"
        else:
            shown = value if isinstance(value, str) else ""
        return Item(
            element, kind, self._name(found, element), shown, secret, found.get("AXEnabled") is not False
        )

    def _menus(self, app: RunningApp) -> list[str]:
        """List the menus, apart from Apple's, which holds Restart and Log Out."""
        bar = _get(self._root(app), "AXMenuBar")
        lines = []
        for menu in _children(bar)[1:] if bar is not None else []:
            inside = _children(menu)
            names = [clean(_get(item, "AXTitle")) for item in (_children(inside[0]) if inside else [])]
            if names := [name for name in names if name and name != "Services"]:
                lines.append(f"{clean(_get(menu, 'AXTitle'))}: {', '.join(names[:40])}")
        return lines

    def current(self, item: Item) -> Item | None:
        """Return how an item is now, or None if it is gone."""
        found = _read(item.element)
        if _KINDS.get(str(found.get("AXRole"))) is None:
            return None
        return self._item(found, item.element, item.kind)

    # Acting

    def press(self, item: Item) -> bool:
        """Press something, or select it if it is a row."""
        if item.kind == "row":
            return _set(item.element, "AXSelected", True)
        available = _actions(item.element)
        for action in ("AXPress", "AXPick", "AXConfirm", "AXOpen", "AXShowMenu"):
            if action in available:
                return _do(item.element, action)
        return False

    def open_choices(self, item: Item) -> list[tuple[str, Any]]:
        """Open a menu of choices and return them."""
        # Every second press only closes the menu.
        for _attempt in range(4):
            _do(item.element, "AXPress")
            for _wait in range(12):
                time.sleep(0.05)
                inside = _children(item.element)
                if inside and (found := _children(inside[0])):
                    return [(clean(_get(choice, "AXTitle")), choice) for choice in found]
        return []

    def choose(self, item: Item, value: str) -> str | None:
        """Pick a choice. Returns what went wrong, if anything."""
        if clean(_get(item.element, "AXValue")) == value:
            return None
        offered = self.open_choices(item)
        if not offered:
            return "could not be opened"
        names = [name for name, _choice in offered]
        if value not in names:
            if inside := _children(item.element):
                _do(inside[0], "AXCancel")
            return f"does not offer {value!r}. It offers: {', '.join(filter(None, names))[:400]}"
        _do(offered[names.index(value)][1], "AXPress")
        took = _until(lambda: clean(_get(item.element, "AXValue")) == value)
        return None if took else f"did not take {value!r}"

    def type_into(self, item: Item, value: str) -> bool:
        """Replace a field's text, and return whether the field now holds it."""
        _set(item.element, "AXFocused", True)
        _set(item.element, "AXValue", value)

        def holds_it() -> bool:
            now = _get(item.element, "AXValue")
            # An app may tidy up what is typed, such as adding spaces to a phone number.
            return isinstance(now, str) and _bare(now) == _bare(value)

        return _until(holds_it)

    def find_menu_item(self, app: RunningApp, path: list[str]) -> tuple[Any, list[str]]:
        """Return a menu item, or None with what the last menu found offers."""
        bar = _get(self._root(app), "AXMenuBar")
        level = _children(bar)[1:] if bar is not None else []
        found = None
        for wanted in path:
            names = [clean(_get(item, "AXTitle")) for item in level]
            plain = [_plain(name) for name in names]
            if _plain(wanted) not in plain:
                return None, [name for name in names if name]
            found = level[plain.index(_plain(wanted))]
            inside = _children(found)
            level = _children(inside[0]) if inside else []
        return found, []

    def menu_ready(self, app: RunningApp, path: list[str]) -> bool:
        """Return whether a menu item can be used now. Apps update this a moment late."""
        for _attempt in range(3):
            found, _ = self.find_menu_item(app, path)
            if found is not None and _get(found, "AXEnabled") is not False:
                return True
            time.sleep(0.25)
        return False

    def use_menu(self, app: RunningApp, path: list[str]) -> bool:
        found, _ = self.find_menu_item(app, path)
        return found is not None and _do(found, "AXPress")

    def bring_to_front(self, app: RunningApp) -> bool:
        """Make an app the one with the keyboard."""
        import AppKit

        running = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(app.pid)
        if running is None:
            return False
        running.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        _set(self._root(app), "AXFrontmost", True)
        for _wait in range(30):
            time.sleep(0.05)
            front = self.front()
            if front is not None and front.pid == app.pid:
                # Its menus update just after.
                time.sleep(0.3)
                return True
        return False

    def press_return(self, app: RunningApp, item: Item) -> bool:
        """Press Return in a field, only if that field really has the keyboard."""
        _set(item.element, "AXFocused", True)
        time.sleep(0.1)
        front = self.front()
        focused = _get(self._root(app), "AXFocusedUIElement")
        if front is None or front.pid != app.pid or focused is None:
            return False
        if clean(_get(focused, "AXValue")) != clean(_get(item.element, "AXValue")):
            return False
        quartz = _quartz()
        self._own_input = time.monotonic()
        for down in (True, False):
            event = quartz.CGEventCreateKeyboardEvent(None, 36, down)
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)
        return True


def _other_names(pid: int) -> list[str]:
    import AppKit

    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    if app is None:
        return []
    place = app.bundleURL()
    file = str(place.lastPathComponent() or "").removesuffix(".app") if place is not None else ""
    return [name for name in (str(app.localizedName() or ""), file) if name]


def _until(happened: Callable[[], bool]) -> bool:
    """Wait for an app to show a change, which a busy Mac can delay."""
    end = time.monotonic() + _CHANGE_SECONDS
    while not (done := happened()) and time.monotonic() < end:
        time.sleep(0.05)
    return done


def _plain(name: str) -> str:
    return clean(name).rstrip("….").casefold()


def _bare(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _line(item: Item, found: dict[str, Any]) -> str:
    line = f'{item.kind} "{item.name}"'
    if item.secret:
        return f"{line} (only the user can fill this in)"
    if item.kind in ("checkbox", "option"):
        line += f" ({item.value})"
    elif item.kind in ("field", "choice") and item.value and clean(item.value) != item.name:
        line += f' = "{clean(item.value)[:1_000]}"'
    if item.kind == "row" and found.get("AXSelected"):
        line += " (selected)"
    return line if item.enabled else f"{line} (disabled)"


def _parent(pid: int) -> int:
    """Return the process that started another, or 0 if macOS doesn't say."""
    import ctypes

    # struct proc_bsdinfo, where the parent is the fifth 32-bit number.
    info = (ctypes.c_uint32 * 34)()
    size = ctypes.CDLL(None).proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, ctypes.sizeof(info))
    return int(info[4]) if size > 0 else 0
