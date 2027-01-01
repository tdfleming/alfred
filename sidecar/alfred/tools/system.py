"""macOS system control tools and TCC permission diagnostics."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote_plus, urlparse

from alfred.tools.approvals import ApprovalScope, typed_by_user
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyTier

_EXEC_TIMEOUT_SECONDS = 10.0
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})

_PERMISSION_INSTRUCTIONS: dict[str, str] = {
    "microphone": (
        "Microphone: enable in System Settings → Privacy & Security → Microphone."
    ),
    "accessibility": (
        "Accessibility: enable in System Settings → Privacy & Security → Accessibility."
    ),
    "screen_recording": (
        "Screen Recording: enable in System Settings → Privacy & Security → Screen Recording."
    ),
}


@dataclass(frozen=True)
class PermissionStatus:
    """Snapshot of macOS TCC permissions required by Alfred."""

    microphone: bool
    accessibility: bool
    screen_recording: bool

    def to_dict(self) -> dict[str, bool]:
        """Serialize permission flags as a plain dictionary."""
        return asdict(self)

    def missing_instructions(self) -> list[str]:
        """Return System Settings guidance for every denied permission."""
        messages: list[str] = []
        if not self.microphone:
            messages.append(_PERMISSION_INSTRUCTIONS["microphone"])
        if not self.accessibility:
            messages.append(_PERMISSION_INSTRUCTIONS["accessibility"])
        if not self.screen_recording:
            messages.append(_PERMISSION_INSTRUCTIONS["screen_recording"])
        return messages


def _check_microphone() -> bool:
    try:
        import AVFoundation

        status = AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_(
            AVFoundation.AVMediaTypeAudio
        )
        return bool(status == AVFoundation.AVAuthorizationStatusAuthorized)
    except Exception:
        return False


def _check_accessibility() -> bool:
    try:
        import ApplicationServices

        return bool(ApplicationServices.AXIsProcessTrusted())
    except Exception:
        return False


def _check_screen_recording() -> bool:
    try:
        import Quartz

        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def check_macos_permissions() -> PermissionStatus:
    """Query macOS microphone, accessibility, and screen recording permissions."""
    return PermissionStatus(
        microphone=_check_microphone(),
        accessibility=_check_accessibility(),
        screen_recording=_check_screen_recording(),
    )


_PERMISSION_SETTINGS_URLS: dict[str, str] = {
    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
}


def request_macos_permission(permission: str) -> PermissionStatus:
    """Trigger the native macOS permission prompt (if supported) and open System Settings."""
    import subprocess

    if permission not in _PERMISSION_SETTINGS_URLS:
        raise ValueError(f"Unknown permission: {permission!r}")

    if permission == "accessibility":
        try:
            import ApplicationServices

            ApplicationServices.AXIsProcessTrustedWithOptions(
                {ApplicationServices.kAXTrustedCheckOptionPrompt: True}
            )
        except Exception:
            pass
    elif permission == "screen_recording":
        try:
            import Quartz

            Quartz.CGRequestScreenCaptureAccess()
        except Exception:
            pass
    elif permission == "microphone":
        try:
            import AVFoundation

            AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                AVFoundation.AVMediaTypeAudio, None
            )
        except Exception:
            pass

    url = _PERMISSION_SETTINGS_URLS[permission]
    with contextlib.suppress(Exception):
        subprocess.Popen(
            ["/usr/bin/open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    return check_macos_permissions()


async def _run_exec(cmd: list[str], timeout: float = _EXEC_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    """Execute a command without a shell, terminating it on timeout or cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return -1, "", f"Command timed out after {timeout:.1f}s."
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise

    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace").strip(),
        stderr_b.decode("utf-8", errors="replace").strip(),
    )


def _validate_app_name(raw: Any) -> tuple[str | None, str]:
    if not isinstance(raw, str):
        return None, "app_name must be a string."
    name = raw.strip()
    if not name or "\x00" in name:
        return None, "app_name must be a non-empty string."
    if name.startswith("-"):
        return None, "app_name cannot start with '-'."
    return name, ""


def _close_app_scope(args: dict[str, Any]) -> ApprovalScope | None:
    app_name, _err = _validate_app_name(args.get("app_name"))
    if app_name is None:
        return None
    return ApprovalScope("app", app_name.casefold(), f"quit {app_name}")


def _validate_http_url(raw: Any) -> tuple[str | None, str]:
    if not isinstance(raw, str):
        return None, "url must be a string."
    url = raw.strip()
    if not url or "\x00" in url:
        return None, "url must be a non-empty string."
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed.netloc:
        return None, "Only http:// and https:// URLs are allowed."
    return url, ""


class SystemToolProvider:
    """Provides safe and confirmed macOS system utilities."""

    def __init__(self, *, window_mode_hook: Any | None = None) -> None:
        self._window_mode_hook = window_mode_hook

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="get_time",
                description="Get the current local date, time, and timezone.",
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.SAFE,
                handler=self._get_time,
                summary_builder=lambda _args: "Check current time",
            ),
            Tool(
                name="set_volume",
                description="Set macOS output volume between 0 and 100.",
                parameters={
                    "type": "object",
                    "properties": {
                        "level": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 100,
                            "description": "Target output volume percentage (0-100).",
                        }
                    },
                    "required": ["level"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._set_volume,
                summary_builder=lambda args: f"Set output volume to {args.get('level')}%",
            ),
            Tool(
                name="open_app",
                description="Launch or focus a macOS application by name.",
                parameters={
                    "type": "object",
                    "properties": {
                        "app_name": {
                            "type": "string",
                            "description": "Application name, e.g. 'Safari' or 'Notes'.",
                        }
                    },
                    "required": ["app_name"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._open_app,
                summary_builder=lambda args: f"Open application '{args.get('app_name', '')}'",
            ),
            Tool(
                name="close_app",
                description="Quit a running macOS application by name.",
                parameters={
                    "type": "object",
                    "properties": {
                        "app_name": {
                            "type": "string",
                            "description": "Application name to quit.",
                        }
                    },
                    "required": ["app_name"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._close_app,
                approval_scope=_close_app_scope,
                summary_builder=lambda args: f"Quit application '{args.get('app_name', '')}'",
            ),
            Tool(
                name="open_url",
                description=(
                    "Open an http:// or https:// URL in the default browser, to show it to the "
                    "user. This does not return the page's content."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "Web URL starting with http:// or https://.",
                        }
                    },
                    "required": ["url"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._open_url,
                sends_out=lambda args, text: not typed_by_user(str(args.get("url", "")), text),
                summary_builder=lambda args: f"Open URL {args.get('url', '')}",
            ),
            Tool(
                name="web_search",
                description="Search the web by opening the query in the default browser.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query text.",
                        }
                    },
                    "required": ["query"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._web_search,
                sends_out=lambda _args, _text: True,
                summary_builder=lambda args: f"Web search for '{args.get('query', '')}'",
            ),
            Tool(
                name="check_permissions",
                description=(
                    "Check macOS Microphone, Accessibility, and Screen Recording permissions."
                ),
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.SAFE,
                handler=self._check_permissions,
                summary_builder=lambda _args: "Check macOS permissions",
            ),
            Tool(
                name="set_window_mode",
                description=(
                    "Switch Alfred's own desktop window between 'orb' (compact floating orb) "
                    "and 'hud' (full expanded HUD dashboard). Always use this tool directly "
                    "instead of clicking on screen or using mouse/vision tools when asked to "
                    "switch, collapse, minimize, or expand Alfred's view."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "mode": {
                            "type": "string",
                            "enum": ["orb", "hud"],
                            "description": (
                                "Target Alfred window mode: 'orb' to collapse/minimize to the "
                                "floating orb, or 'hud' to open/expand the full HUD."
                            ),
                        }
                    },
                    "required": ["mode"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._set_window_mode,
                summary_builder=lambda args: f"Switch Alfred view to {args.get('mode', '?')}",
            ),
        ]

    @staticmethod
    def _get_time(_args: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now().astimezone()
        return {
            "iso": now.isoformat(),
            "formatted": now.strftime("%A, %B %d, %Y %I:%M:%S %p %Z"),
            "timezone": now.tzname() or "",
        }

    @staticmethod
    async def _set_volume(args: dict[str, Any]) -> dict[str, Any]:
        raw_level = args.get("level")
        if isinstance(raw_level, bool) or not isinstance(raw_level, (int, float)):
            return {"error": "level must be a number between 0 and 100."}
        level = max(0, min(100, int(round(raw_level))))
        code, _stdout, stderr = await _run_exec(
            ["osascript", "-e", f"set volume output volume {level}"]
        )
        if code != 0:
            return {"error": stderr or f"osascript exited with code {code}."}
        return {"ok": True, "level": level}

    @staticmethod
    async def _open_app(args: dict[str, Any]) -> dict[str, Any]:
        app_name, err = _validate_app_name(args.get("app_name"))
        if app_name is None:
            return {"error": err}
        code, _stdout, stderr = await _run_exec(["open", "-a", app_name])
        if code != 0:
            return {"error": stderr or f"Failed to open '{app_name}' (exit {code})."}
        return {"ok": True, "app_name": app_name}

    @staticmethod
    async def _close_app(args: dict[str, Any]) -> dict[str, Any]:
        app_name, err = _validate_app_name(args.get("app_name"))
        if app_name is None:
            return {"error": err}
        # Pass app_name through argv to avoid AppleScript string-literal injection.
        code, _stdout, stderr = await _run_exec(
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                "tell application (item 1 of argv) to quit",
                "-e",
                "end run",
                "--",
                app_name,
            ]
        )
        if code != 0:
            return {"error": stderr or f"Failed to quit '{app_name}' (exit {code})."}
        return {"ok": True, "app_name": app_name}

    @staticmethod
    async def _open_url(args: dict[str, Any]) -> dict[str, Any]:
        url, err = _validate_http_url(args.get("url"))
        if url is None:
            return {"error": err}
        code, _stdout, stderr = await _run_exec(["open", url])
        if code != 0:
            return {"error": stderr or f"Failed to open URL (exit {code})."}
        return {"ok": True, "url": url}

    @staticmethod
    async def _web_search(args: dict[str, Any]) -> dict[str, Any]:
        raw_query = args.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return {"error": "query must be a non-empty string."}
        query = raw_query.strip()
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"
        code, _stdout, stderr = await _run_exec(["open", url])
        if code != 0:
            return {"error": stderr or f"Failed to open browser search (exit {code})."}
        return {"ok": True, "query": query, "url": url}

    @staticmethod
    def _check_permissions(_args: dict[str, Any]) -> dict[str, Any]:
        status = check_macos_permissions()
        payload: dict[str, Any] = status.to_dict()
        payload["all_granted"] = (
            status.microphone and status.accessibility and status.screen_recording
        )
        payload["instructions"] = status.missing_instructions()
        return payload

    async def _set_window_mode(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_mode = args.get("mode")
        if not isinstance(raw_mode, str):
            return {"error": "mode must be 'orb' or 'hud'."}
        mode = raw_mode.strip().lower()
        if mode not in {"orb", "hud"}:
            return {"error": "mode must be 'orb' or 'hud'."}
        if self._window_mode_hook is None or not hasattr(self._window_mode_hook, "set_window_mode"):
            return {"error": "Alfred desktop UI is not connected."}
        delivered = await self._window_mode_hook.set_window_mode(mode)
        if not delivered:
            return {"error": "Alfred desktop UI is not connected."}
        return {"ok": True, "mode": mode}
