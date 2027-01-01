"""Rex terminal multiplexer client and workspace control tools for Alfred."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
from pathlib import Path
from typing import Any

from alfred.config import Settings
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyGuard, SafetyTier

logger = logging.getLogger(__name__)

DEFAULT_REX_HELPER_PATH = Path(
    "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
)
_SUBPROCESS_STREAM_LIMIT = 8 * 1024 * 1024
_DEFAULT_TIMEOUT_SECONDS = 15.0
_VALID_SPLIT_DIRECTIONS = frozenset({"right", "left", "above", "below"})


class RexError(RuntimeError):
    """Raised when a Rex CLI invocation fails or Rex is unavailable."""


def _is_gui_app_binary(path: str) -> bool:
    return path.replace("\\", "/").lower().endswith("/rex.app/contents/macos/rex")


def resolve_rex_binary(configured: str = "") -> str | None:
    """Locate the Rex CLI helper binary (never the GUI app executable)."""
    if configured and configured.strip():
        candidate = Path(configured.strip()).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None

    which_match = shutil.which("rex")
    if which_match and not _is_gui_app_binary(which_match):
        return which_match

    if DEFAULT_REX_HELPER_PATH.is_file() and os.access(DEFAULT_REX_HELPER_PATH, os.X_OK):
        return str(DEFAULT_REX_HELPER_PATH)

    return None


def build_tool_env(rex_binary: str | None = None) -> dict[str, str]:
    """Return an environment dict with Rex helper, ~/.local/bin, and Homebrew on PATH."""
    env = dict(os.environ)
    extra_dirs: list[str] = []
    if rex_binary:
        extra_dirs.append(str(Path(rex_binary).parent))
    extra_dirs.extend(
        [
            str(Path("~/.local/bin").expanduser()),
            "/opt/homebrew/bin",
        ]
    )

    existing_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    seen: set[str] = set()
    merged: list[str] = []
    for entry in [*extra_dirs, *existing_parts]:
        if entry and entry not in seen:
            seen.add(entry)
            merged.append(entry)
    env["PATH"] = os.pathsep.join(merged)
    return env


def _parse_json_output(raw: str, context: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RexError(f"Invalid JSON from rex {context}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RexError(f"Expected JSON object from rex {context}, got {type(parsed).__name__}")
    return parsed


def _tail_lines(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    lines = text.splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join(lines[-limit:])


def _open_tab_summary(args: dict[str, Any]) -> str:
    """Describe a rex_open_tab call, spelling out any command so it can be approved knowingly."""
    label = args.get("label") or "Alfred"
    command = args.get("command")
    if not command:
        return f"Open Rex tab '{label}'"
    rendered = (
        shlex.join(str(part) for part in command) if isinstance(command, list) else str(command)
    )
    return f"Run in Rex tab '{label}': {rendered[:120]}"


class RexClient:
    """Async subprocess client wrapping the Rex CLI helper binary."""

    def __init__(self, settings: Settings, safety_guard: SafetyGuard) -> None:
        self.settings = settings
        self.safety_guard = safety_guard

    def binary_path(self) -> str | None:
        """Return the resolved Rex CLI binary path, or None if unavailable."""
        return resolve_rex_binary(self.settings.coding.rex_binary)

    async def _run(
        self,
        args: list[str],
        *,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        binary = self.binary_path()
        if not binary:
            raise RexError(
                "Rex CLI binary not found. Verify Rex.app is installed or set coding.rex_binary."
            )
        env = build_tool_env(binary)
        try:
            proc = await asyncio.create_subprocess_exec(
                binary,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=_SUBPROCESS_STREAM_LIMIT,
            )
        except OSError as exc:
            raise RexError(f"Failed to launch Rex CLI: {exc}") from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise RexError(f"Rex command timed out after {timeout:.0f}s: {' '.join(args[:3])}") from exc

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = stderr or stdout.strip() or f"exit code {proc.returncode}"
            detail = self.safety_guard.redact_text(detail)
            raise RexError(f"rex {' '.join(args[:2])} failed: {detail}")
        return stdout

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List active Rex sessions."""
        raw = await self._run(["ls", "--json"])
        payload = _parse_json_output(raw, "ls")
        sessions = payload.get("sessions")
        if not isinstance(sessions, list):
            return []
        return [item for item in sessions if isinstance(item, dict)]

    async def inspect_session(self, session_id: str) -> dict[str, Any]:
        """Inspect a Rex session's layout, windows, and focused blocks."""
        sid = session_id.strip()
        if not sid:
            raise RexError("session_id must be a non-empty string.")
        raw = await self._run(["session", "inspect", sid, "--json"])
        return _parse_json_output(raw, "session inspect")

    async def capture_pane(self, block_id: str, tail_lines: int = 100) -> str:
        """Capture and redact the trailing lines of a Rex pane."""
        bid = block_id.strip()
        if not bid:
            raise RexError("block_id must be a non-empty string.")
        raw = await self._run(["capture", "-b", bid, "--trim", "--unwrap"])
        bounded_lines = max(1, min(int(tail_lines), 1000))
        return self.safety_guard.redact_text(_tail_lines(raw, bounded_lines))

    async def open_tab(
        self,
        *,
        cwd: str | None = None,
        label: str | None = None,
        session_id: str | None = None,
        split_block_id: str | None = None,
        split_direction: str = "right",
        command: list[str] | None = None,
        focus_app: bool = True,
        focus_pane: bool = True,
        keep_open: bool = False,
    ) -> dict[str, Any]:
        """Create a Rex session, tab, or split pane and optionally focus it in Rex.app."""
        resolved_cwd: str | None = None
        if cwd and cwd.strip():
            expanded = str(Path(cwd.strip()).expanduser().resolve(strict=False))
            allowed, reason = self.safety_guard.check_path_access(expanded)
            if not allowed:
                raise RexError(reason)
            if not Path(expanded).is_dir():
                raise RexError(f"Working directory does not exist: {expanded}")
            resolved_cwd = expanded

        direction = (split_direction or "right").strip().lower()
        if direction not in _VALID_SPLIT_DIRECTIONS:
            raise RexError(
                f"Invalid split_direction {split_direction!r}; choose from {sorted(_VALID_SPLIT_DIRECTIONS)}"
            )

        clean_label = (label or "").strip() or "Alfred"
        clean_cmd = [str(part) for part in (command or []) if str(part) != ""]

        if split_block_id and split_block_id.strip():
            argv = ["split", "-b", split_block_id.strip(), f"--split={direction}"]
            if resolved_cwd:
                argv.extend(["-c", resolved_cwd])
            if label and label.strip():
                argv.extend(["--label", clean_label])
            if not focus_pane:
                argv.append("--focus=false")
            if keep_open:
                argv.append("--keep-open")
            argv.append("--json")
            context = "split"
        elif session_id and session_id.strip():
            argv = ["window", "new", clean_label, "-s", session_id.strip()]
            if resolved_cwd:
                argv.extend(["-c", resolved_cwd])
            if not focus_pane:
                argv.append("--focus=false")
            if keep_open:
                argv.append("--keep-open")
            argv.append("--json")
            context = "window new"
        else:
            argv = ["new", clean_label]
            if resolved_cwd:
                argv.extend(["-c", resolved_cwd])
            argv.extend(["--window", clean_label])
            if keep_open:
                argv.append("--keep-open")
            argv.append("--json")
            context = "new"

        if clean_cmd:
            argv.append("--")
            argv.extend(clean_cmd)

        raw = await self._run(argv)
        data = _parse_json_output(raw, context)

        out_session_id = data.get("session_id") or (session_id.strip() if session_id else None)
        window_id = data.get("window_id")
        block_ids = data.get("block_ids")
        if not isinstance(block_ids, list):
            initial_windows = data.get("initial_windows")
            if isinstance(initial_windows, list) and initial_windows:
                first_win = initial_windows[0]
                if isinstance(first_win, dict):
                    window_id = window_id or first_win.get("window_id")
                    if isinstance(first_win.get("block_ids"), list):
                        block_ids = first_win["block_ids"]

        block_id = block_ids[0] if isinstance(block_ids, list) and block_ids else None
        if not out_session_id and isinstance(block_id, str) and ":" in block_id:
            parts = block_id.split(":")
            if len(parts) >= 2 and parts[0] == "block":
                out_session_id = None

        focused_app = False
        if focus_app and isinstance(out_session_id, str) and out_session_id.strip():
            try:
                await self._run(
                    ["do", "session.select", f"session_id={out_session_id.strip()}"],
                    timeout=5.0,
                )
                focused_app = True
            except RexError as exc:
                logger.debug("Best-effort rex session.select failed: %s", exc)

        return {
            "session_id": out_session_id,
            "window_id": window_id,
            "block_id": block_id,
            "focused_app": focused_app,
            "label": clean_label,
            "cwd": resolved_cwd,
        }

    async def send_input(
        self,
        block_id: str,
        *,
        text: str | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Send literal text and/or a named key to an existing Rex pane."""
        bid = block_id.strip()
        if not bid:
            raise RexError("block_id must be a non-empty string.")
        has_text = text is not None and text != ""
        has_key = key is not None and key.strip() != ""
        if not has_text and not has_key:
            raise RexError("Provide 'text' and/or 'key' to send to the Rex pane.")

        if has_text:
            await self._run(["send", "-b", bid, "--", str(text)])
        if has_key:
            await self._run(["send-key", "-b", bid, str(key).strip()])

        return {
            "ok": True,
            "block_id": bid,
            "sent_text": has_text,
            "sent_key": str(key).strip() if has_key else None,
        }


class RexToolProvider:
    """Exposes direct Rex workspace inspection and control tools to Alfred."""

    def __init__(self, rex_client: RexClient, safety_guard: SafetyGuard) -> None:
        self.rex_client = rex_client
        self.safety_guard = safety_guard

    def _pre_check_send_input(self, args: dict[str, Any]) -> str | None:
        text = args.get("text")
        if isinstance(text, str) and text.strip():
            allowed, reason = self.safety_guard.check_shell_command(text)
            if not allowed:
                return reason
        return None

    def _pre_check_open_tab(self, args: dict[str, Any]) -> str | None:
        cwd = args.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            allowed, reason = self.safety_guard.check_path_access(cwd)
            if not allowed:
                return reason
        command = args.get("command")
        if isinstance(command, list) and command:
            joined = " ".join(str(part) for part in command)
            allowed, reason = self.safety_guard.check_shell_command(joined)
            if not allowed:
                return reason
        elif isinstance(command, str) and command.strip():
            allowed, reason = self.safety_guard.check_shell_command(command)
            if not allowed:
                return reason
        return None

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="rex_list_sessions",
                description=(
                    "List active Rex terminal sessions along with their windows, active window ID, "
                    "and focused block IDs."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "include_windows": {
                            "type": "boolean",
                            "description": "Include per-session window and focused block metadata.",
                        }
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._list_sessions,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda _args: "List Rex sessions",
            ),
            Tool(
                name="rex_capture_pane",
                description=(
                    "Capture recent terminal output from a Rex pane (block_id). Secrets are "
                    "automatically redacted."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "block_id": {
                            "type": "string",
                            "description": "Full Rex block ID to capture.",
                        },
                        "tail_lines": {
                            "type": "integer",
                            "description": "Maximum number of trailing lines to return (default 100).",
                        },
                    },
                    "required": ["block_id"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._capture_pane,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda args: f"Capture Rex pane {args.get('block_id', '')}",
            ),
            Tool(
                name="rex_open_tab",
                description=(
                    "Create a new Rex session, tab (window), or split pane, optionally running a "
                    "command in a working directory. Running a command requires user confirmation."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "cwd": {
                            "type": "string",
                            "description": "Working directory path for the new terminal.",
                        },
                        "label": {
                            "type": "string",
                            "description": "Session/tab/pane label.",
                        },
                        "session_id": {
                            "type": "string",
                            "description": "Existing Rex session ID to open a new tab inside.",
                        },
                        "split_block_id": {
                            "type": "string",
                            "description": "Existing Rex block ID to split beside.",
                        },
                        "split_direction": {
                            "type": "string",
                            "enum": ["right", "left", "above", "below"],
                            "description": "Split direction when split_block_id is provided.",
                        },
                        "command": {
                            "type": ["array", "string"],
                            "items": {"type": "string"},
                            "description": (
                                "Optional command to run, as a list of arguments or one line."
                            ),
                        },
                        "focus_app": {
                            "type": "boolean",
                            "description": "Ask Rex.app to select the session (best-effort).",
                        },
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._open_tab,
                pre_check=self._pre_check_open_tab,
                # A command is arbitrary code execution, so gate it like run_shell.
                confirm_when=lambda args: bool(args.get("command")),
                destructive=True,
                summary_builder=_open_tab_summary,
            ),
            Tool(
                name="rex_send_input",
                description=(
                    "Send literal text and/or a named key (e.g. 'enter', 'ctrl+c') to an existing "
                    "Rex pane. Requires user confirmation."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "block_id": {
                            "type": "string",
                            "description": "Full Rex block ID to receive input.",
                        },
                        "text": {
                            "type": "string",
                            "description": "Literal text to type into the pane.",
                        },
                        "key": {
                            "type": "string",
                            "description": "Optional key name to press (e.g. 'enter', 'ctrl+c').",
                        },
                    },
                    "required": ["block_id"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._send_input,
                pre_check=self._pre_check_send_input,
                summary_builder=lambda args: (
                    f"Send input to Rex pane {args.get('block_id', '')}"
                ),
            ),
        ]

    async def _list_sessions(self, args: dict[str, Any]) -> dict[str, Any]:
        include_windows = bool(args.get("include_windows", True))
        sessions = await self.rex_client.list_sessions()
        if not include_windows:
            return {"sessions": sessions}
        enriched: list[dict[str, Any]] = []
        for sess in sessions:
            item = dict(sess)
            sid = sess.get("session_id")
            if isinstance(sid, str) and sid:
                try:
                    info = await self.rex_client.inspect_session(sid)
                    item["active_window_id"] = info.get("active_window_id")
                    windows = info.get("windows")
                    if isinstance(windows, list):
                        item["windows"] = [
                            {
                                "window_id": w.get("window_id"),
                                "label": w.get("label"),
                                "focused_block_id": w.get("focused_block_id"),
                            }
                            for w in windows
                            if isinstance(w, dict)
                        ]
                except RexError as exc:
                    item["inspect_error"] = str(exc)
            enriched.append(item)
        return {"sessions": enriched}

    async def _capture_pane(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = str(args.get("block_id", "")).strip()
        if not block_id:
            return {"error": "block_id must be a non-empty string."}
        raw_tail = args.get("tail_lines", 100)
        tail_lines = raw_tail if isinstance(raw_tail, int) and not isinstance(raw_tail, bool) else 100
        output = await self.rex_client.capture_pane(block_id, tail_lines=tail_lines)
        return {"block_id": block_id, "output": output}

    async def _open_tab(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_cmd = args.get("command")
        cmd_list: list[str] | None = None
        if isinstance(raw_cmd, list):
            cmd_list = [str(part) for part in raw_cmd]
        elif isinstance(raw_cmd, str) and raw_cmd.strip():
            cmd_list = shlex.split(raw_cmd.strip())
        return await self.rex_client.open_tab(
            cwd=str(args["cwd"]) if args.get("cwd") else None,
            label=str(args["label"]) if args.get("label") else None,
            session_id=str(args["session_id"]) if args.get("session_id") else None,
            split_block_id=str(args["split_block_id"]) if args.get("split_block_id") else None,
            split_direction=str(args.get("split_direction") or "right"),
            command=cmd_list,
            focus_app=bool(args.get("focus_app", True)),
        )

    async def _send_input(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = str(args.get("block_id", "")).strip()
        text = str(args["text"]) if args.get("text") is not None else None
        key = str(args["key"]) if args.get("key") is not None else None
        return await self.rex_client.send_input(block_id, text=text, key=key)
