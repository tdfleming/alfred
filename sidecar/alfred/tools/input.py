"""Quartz CGEvent mouse, scroll, shortcut, and credential-guarded typing tools."""

from __future__ import annotations

from typing import Any

from alfred.tools.accessibility import Apps, clean
from alfred.tools.off_limits import RunningApp, is_alfred, why_off_limits, why_part_off_limits
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyGuard, SafetyTier

ACCESSIBILITY_ERROR = (
    "Accessibility permission is not granted. "
    "Enable Alfred in System Settings → Privacy & Security → Accessibility and try again."
)

# macOS virtual key codes (ANSI US keyboard layout).
_KEY_CODES: dict[str, int] = {
    "a": 0,
    "s": 1,
    "d": 2,
    "f": 3,
    "h": 4,
    "g": 5,
    "z": 6,
    "x": 7,
    "c": 8,
    "v": 9,
    "b": 11,
    "q": 12,
    "w": 13,
    "e": 14,
    "r": 15,
    "y": 16,
    "t": 17,
    "1": 18,
    "2": 19,
    "3": 20,
    "4": 21,
    "6": 22,
    "5": 23,
    "=": 24,
    "9": 25,
    "7": 26,
    "-": 27,
    "8": 28,
    "0": 29,
    "]": 30,
    "o": 31,
    "u": 32,
    "[": 33,
    "i": 34,
    "p": 35,
    "return": 36,
    "enter": 36,
    "l": 37,
    "j": 38,
    "'": 39,
    "k": 40,
    ";": 41,
    "\\": 42,
    ",": 43,
    "/": 44,
    "n": 45,
    "m": 46,
    ".": 47,
    "tab": 48,
    "space": 49,
    "`": 50,
    "delete": 51,
    "backspace": 51,
    "escape": 53,
    "esc": 53,
    "forwarddelete": 117,
    "f1": 122,
    "f2": 120,
    "f3": 99,
    "f4": 118,
    "f5": 96,
    "f6": 97,
    "f7": 98,
    "f8": 100,
    "f9": 101,
    "f10": 109,
    "f11": 103,
    "f12": 111,
    "home": 115,
    "pageup": 116,
    "end": 119,
    "pagedown": 121,
    "left": 123,
    "right": 124,
    "down": 125,
    "up": 126,
}

_MODIFIER_ALIASES: dict[str, str] = {
    "command": "command",
    "cmd": "command",
    "super": "command",
    "meta": "command",
    "shift": "shift",
    "option": "option",
    "opt": "option",
    "alt": "option",
    "control": "control",
    "ctrl": "control",
}


def is_accessibility_trusted() -> bool:
    """Return True when macOS Accessibility (AXIsProcessTrusted) is enabled."""
    try:
        import ApplicationServices

        return bool(ApplicationServices.AXIsProcessTrusted())
    except Exception:
        return False


def _load_quartz() -> Any:
    import Quartz

    return Quartz


def _permission_denied() -> dict[str, Any]:
    return {"error": ACCESSIBILITY_ERROR, "status": "permission_denied"}


def _chunk_utf16(text: str, max_units: int = 20) -> list[str]:
    """Split text into chunks of at most max_units UTF-16 code units without splitting surrogates."""
    chunks: list[str] = []
    current: list[str] = []
    units = 0
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if current and units + ch_units > max_units:
            chunks.append("".join(current))
            current = [ch]
            units = ch_units
        else:
            current.append(ch)
            units += ch_units
    if current:
        chunks.append("".join(current))
    return chunks


def click_target(apps: Apps, x: float, y: float) -> tuple[RunningApp | None, str | None]:
    """Return the app a click would land in, and why it must not be clicked, if so."""
    found = apps.at(x, y)
    for app in found:
        if is_alfred(app):
            return app, (
                "Alfred's own window is at that place, and he must not click in it. Use "
                "look_at_app and press_in_app instead, or ask the user to move it."
            )
        if reason := why_off_limits(app):
            return app, reason
    return (found[-1] if found else None), None


def typing_target(apps: Apps) -> tuple[RunningApp | None, str | None]:
    """Return the app that typing is for, and why it must not get it, if so.

    Alfred's own window is skipped, because the user has just written or approved something in it.
    """
    app = apps.front(skip=is_alfred)
    if app is None:
        return None, "No app is open to type in. Use open_app first."
    if reason := why_off_limits(app):
        return app, reason
    name, secret = apps.focused_name(app)
    if secret:
        return app, "That is a password field, which only the user can fill in. Stop and tell them."
    return app, why_part_off_limits(app, name)


def _shortened(text: str) -> str:
    plain = clean(text)
    return plain if len(plain) <= 200 else f"{plain[:200]}… ({len(text)} characters)"


class InputToolProvider:
    """Provides confirmation-gated Quartz CGEvent input tools."""

    def __init__(self, safety_guard: SafetyGuard, apps: Apps | None = None) -> None:
        self.safety_guard = safety_guard
        self.apps = apps or Apps()
        # The app the card names, so that approval for one can't be used in another.
        self._shown: RunningApp | None = None

    def _into(self) -> str:
        """Name the app that typing is for."""
        if not is_accessibility_trusted():
            return "the app in front"
        app, _ = typing_target(self.apps)
        return app.name if app is not None else "the app in front"

    def _may_click(self, args: dict[str, Any]) -> str | None:
        x, y = args.get("x"), args.get("y")
        if not is_accessibility_trusted() or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return None  # The tool itself explains what is wrong.
        return click_target(self.apps, float(x), float(y))[1]

    def _may_type(self) -> str | None:
        self._shown = None
        if not is_accessibility_trusted():
            return None
        self._shown, reason = typing_target(self.apps)
        return reason

    def _ready_to_type(self) -> dict[str, Any] | None:
        """Give the keyboard to the app on the card, or return why that can't be done."""
        shown, self._shown = self._shown, None
        app, reason = typing_target(self.apps)
        if reason is None and (shown is None or app is None or app.pid != shown.pid):
            reason = "Another app is in front now, so nothing was typed."
        if reason is None and app is not None and not self.apps.bring_to_front(app):
            reason = f"{app.name} could not be brought to the front, so nothing was typed."
        if reason is None:
            # The field with the keyboard can be another one now.
            reason = typing_target(self.apps)[1]
        return {"error": reason, "status": "blocked"} if reason else None

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="mouse_click",
                description="Click at screen coordinates (x, y) using Quartz mouse events.",
                parameters={
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "description": "Horizontal screen coordinate."},
                        "y": {"type": "number", "description": "Vertical screen coordinate."},
                        "button": {
                            "type": "string",
                            "enum": ["left", "right", "center"],
                            "default": "left",
                        },
                        "clicks": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 3,
                            "default": 1,
                        },
                    },
                    "required": ["x", "y"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._checked_click,
                pre_check=self._may_click,
                summary_builder=lambda args: (
                    f"{args.get('button', 'left').capitalize()} click "
                    f"({args.get('clicks', 1)}x) at ({args.get('x')}, {args.get('y')})"
                    f"{self._at(args)}"
                ),
            ),
            Tool(
                name="scroll",
                description="Scroll horizontally (dx) and/or vertically (dy) in pixels.",
                parameters={
                    "type": "object",
                    "properties": {
                        "dx": {"type": "integer", "default": 0},
                        "dy": {"type": "integer", "default": 0},
                        "x": {"type": "number", "description": "Optional cursor x position."},
                        "y": {"type": "number", "description": "Optional cursor y position."},
                    },
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._scroll,
                summary_builder=lambda args: (
                    f"Scroll by (dx={args.get('dx', 0)}, dy={args.get('dy', 0)})"
                ),
            ),
            Tool(
                name="press_shortcut",
                description="Press a keyboard shortcut such as ['command', 'c'].",
                parameters={
                    "type": "object",
                    "properties": {
                        "keys": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "Modifier names followed by the primary key.",
                        }
                    },
                    "required": ["keys"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._press_shortcut,
                pre_check=lambda _args: self._may_type(),
                summary_builder=lambda args: (
                    f"Press shortcut {'+'.join(str(k) for k in (args.get('keys') or []))} in {self._into()}"
                ),
            ),
            Tool(
                name="type_text",
                description="Type text at the active cursor position (blocks detected secrets).",
                parameters={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Text to type."}
                    },
                    "required": ["text"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._type_text,
                pre_check=self._pre_check_type_text,
                summary_builder=lambda args: (
                    f"Type \"{_shortened(str(args.get('text', '')))}\" into {self._into()}"
                ),
            ),
        ]

    def _pre_check_type_text(self, args: dict[str, Any]) -> str | None:
        return self._secret_in(args) or self._may_type()

    def _secret_in(self, args: dict[str, Any]) -> str | None:
        raw_text = args.get("text")
        if not isinstance(raw_text, str):
            return "text must be a string."
        categories = self.safety_guard.check_text_for_secrets(raw_text)
        if categories:
            joined = ", ".join(categories)
            return f"Refused to type text containing sensitive data ({joined})."
        return None

    def _at(self, args: dict[str, Any]) -> str:
        app = click_target(self.apps, float(args["x"]), float(args["y"]))[0]
        return f" in {app.name}" if app is not None else ""

    def _checked_click(self, args: dict[str, Any]) -> dict[str, Any]:
        if reason := self._may_click(args):
            return {"error": reason, "status": "blocked"}
        return self._mouse_click(args)

    @staticmethod
    def _mouse_click(args: dict[str, Any]) -> dict[str, Any]:
        if not is_accessibility_trusted():
            return _permission_denied()

        raw_x = args.get("x")
        raw_y = args.get("y")
        if isinstance(raw_x, bool) or isinstance(raw_y, bool):
            return {"error": "x and y must be numbers."}
        if not isinstance(raw_x, (int, float)) or not isinstance(raw_y, (int, float)):
            return {"error": "x and y must be numbers."}

        button = str(args.get("button") or "left").lower()
        raw_clicks = args.get("clicks", 1)
        if isinstance(raw_clicks, bool) or not isinstance(raw_clicks, int):
            return {"error": "clicks must be an integer between 1 and 3."}
        clicks = max(1, min(3, raw_clicks))

        quartz = _load_quartz()
        button_map = {
            "left": (
                quartz.kCGEventLeftMouseDown,
                quartz.kCGEventLeftMouseUp,
                quartz.kCGMouseButtonLeft,
            ),
            "right": (
                quartz.kCGEventRightMouseDown,
                quartz.kCGEventRightMouseUp,
                quartz.kCGMouseButtonRight,
            ),
            "center": (
                quartz.kCGEventOtherMouseDown,
                quartz.kCGEventOtherMouseUp,
                quartz.kCGMouseButtonCenter,
            ),
        }
        if button not in button_map:
            return {"error": f"Unsupported mouse button: {button}"}

        down_type, up_type, cg_button = button_map[button]
        point = (float(raw_x), float(raw_y))

        for click_state in range(1, clicks + 1):
            down_ev = quartz.CGEventCreateMouseEvent(None, down_type, point, cg_button)
            quartz.CGEventSetIntegerValueField(down_ev, quartz.kCGMouseEventClickState, click_state)
            quartz.CGEventPost(quartz.kCGHIDEventTap, down_ev)

            up_ev = quartz.CGEventCreateMouseEvent(None, up_type, point, cg_button)
            quartz.CGEventSetIntegerValueField(up_ev, quartz.kCGMouseEventClickState, click_state)
            quartz.CGEventPost(quartz.kCGHIDEventTap, up_ev)

        return {"ok": True, "x": float(raw_x), "y": float(raw_y), "button": button, "clicks": clicks}

    @staticmethod
    def _scroll(args: dict[str, Any]) -> dict[str, Any]:
        if not is_accessibility_trusted():
            return _permission_denied()

        raw_dx = args.get("dx", 0)
        raw_dy = args.get("dy", 0)
        if isinstance(raw_dx, bool) or isinstance(raw_dy, bool):
            return {"error": "dx and dy must be integers."}
        dx = int(raw_dx)
        dy = int(raw_dy)

        quartz = _load_quartz()
        raw_x = args.get("x")
        raw_y = args.get("y")
        if (
            raw_x is not None
            and raw_y is not None
            and not isinstance(raw_x, bool)
            and not isinstance(raw_y, bool)
        ):
            move_ev = quartz.CGEventCreateMouseEvent(
                None,
                quartz.kCGEventMouseMoved,
                (float(raw_x), float(raw_y)),
                quartz.kCGMouseButtonLeft,
            )
            quartz.CGEventPost(quartz.kCGHIDEventTap, move_ev)

        scroll_ev = quartz.CGEventCreateScrollWheelEvent2(
            None, quartz.kCGScrollEventUnitPixel, 2, dy, dx, 0
        )
        quartz.CGEventPost(quartz.kCGHIDEventTap, scroll_ev)
        return {"ok": True, "dx": dx, "dy": dy}

    def _press_shortcut(self, args: dict[str, Any]) -> dict[str, Any]:
        if not is_accessibility_trusted():
            return _permission_denied()

        raw_keys = args.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            return {"error": "keys must be a non-empty list of key names."}

        quartz = _load_quartz()
        flag_map = {
            "command": quartz.kCGEventFlagMaskCommand,
            "shift": quartz.kCGEventFlagMaskShift,
            "option": quartz.kCGEventFlagMaskAlternate,
            "control": quartz.kCGEventFlagMaskControl,
        }

        flags = 0
        primary_keys: list[str] = []
        for item in raw_keys:
            token = str(item).strip().lower()
            if not token:
                continue
            if token in _MODIFIER_ALIASES:
                flags |= flag_map[_MODIFIER_ALIASES[token]]
            else:
                primary_keys.append(token)

        if len(primary_keys) != 1:
            return {"error": "Shortcut must specify exactly one non-modifier primary key."}

        key_name = primary_keys[0]
        keycode = _KEY_CODES.get(key_name)
        if keycode is None:
            return {"error": f"Unsupported key name: {key_name}"}
        if problem := self._ready_to_type():
            return problem

        down_ev = quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        if flags:
            quartz.CGEventSetFlags(down_ev, flags)
        quartz.CGEventPost(quartz.kCGHIDEventTap, down_ev)

        up_ev = quartz.CGEventCreateKeyboardEvent(None, keycode, False)
        if flags:
            quartz.CGEventSetFlags(up_ev, flags)
        quartz.CGEventPost(quartz.kCGHIDEventTap, up_ev)

        return {"ok": True, "keys": [str(k) for k in raw_keys]}

    def _type_text(self, args: dict[str, Any]) -> dict[str, Any]:
        # Defense-in-depth secret check in case handler is invoked directly.
        if reason := self._secret_in(args):
            return {"error": reason, "status": "blocked"}

        if not is_accessibility_trusted():
            return _permission_denied()

        text = str(args["text"])
        if not text:
            return {"ok": True, "length": 0}
        if problem := self._ready_to_type():
            return problem

        quartz = _load_quartz()
        for chunk in _chunk_utf16(text):
            utf16_len = len(chunk.encode("utf-16-le")) // 2
            down_ev = quartz.CGEventCreateKeyboardEvent(None, 0, True)
            quartz.CGEventKeyboardSetUnicodeString(down_ev, utf16_len, chunk)
            quartz.CGEventPost(quartz.kCGHIDEventTap, down_ev)

            up_ev = quartz.CGEventCreateKeyboardEvent(None, 0, False)
            quartz.CGEventKeyboardSetUnicodeString(up_ev, utf16_len, chunk)
            quartz.CGEventPost(quartz.kCGHIDEventTap, up_ev)

        return {"ok": True, "length": len(text)}
