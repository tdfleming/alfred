"""Sandboxed note, filesystem, and shell execution tools guarded by SafetyGuard."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
from pathlib import Path
from typing import Any

from alfred.config import Settings
from alfred.tools.approvals import (
    PRIVATE,
    PRIVATE_AND_UNTRUSTED,
    ApprovalScope,
    display_path,
    folder_scope,
)
from alfred.tools.deletes import deletes_files
from alfred.tools.documents import (
    DOCUMENT_TYPES,
    MAX_DOCUMENT_BYTES,
    extract_documents,
    is_searchable,
    redact_document,
)
from alfred.tools.registry import Tool
from alfred.tools.safety import SafetyGuard, SafetyTier
from alfred.tools.web import MAX_TEXT_CHARS, select_text

DEFAULT_SHELL_TIMEOUT_SECONDS = 30.0
MAX_READ_BYTES = 200_000
MAX_SHELL_OUTPUT_CHARS = 50_000
# A longer command is hard to read in full before approving it for good.
_MAX_SAVED_COMMAND_CHARS = 300

_NOTE_SAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WHITESPACE_RE = re.compile(r"\s+")


def _resolve_note_path(
    notes_dir: Path, raw_title: Any, safety_guard: SafetyGuard
) -> tuple[Path | None, str]:
    """Sanitize a note title and verify the resolved path stays strictly inside notes_dir."""
    if not isinstance(raw_title, str):
        return None, "Note title must be a string."
    title = raw_title.strip()
    if not title or "\x00" in title:
        return None, "Note title must be non-empty."
    if "/" in title or "\\" in title or ".." in title or title.startswith("."):
        return None, "Note title cannot contain path separators or traversal sequences."

    stem = title[:-3] if title.lower().endswith(".md") else title
    stem = _WHITESPACE_RE.sub("-", stem.strip())
    stem = _NOTE_SAFE_CHARS_RE.sub("-", stem).strip("-._")
    if not stem or ".." in stem:
        return None, "Note title contains no valid filename characters."

    root_resolved = notes_dir.expanduser().resolve(strict=False)
    candidate = root_resolved / f"{stem}.md"
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        return None, "Note path escapes the configured notes directory."

    allowed, reason = safety_guard.check_path_access(candidate)
    if not allowed:
        return None, reason
    allowed_resolved, reason_resolved = safety_guard.check_path_access(resolved)
    if not allowed_resolved:
        return None, reason_resolved

    return resolved, ""


def _shell_folder(args: dict[str, Any]) -> str:
    """Return the folder a shell command runs in."""
    return str(Path(str(args.get("cwd") or Path.cwd())).expanduser().resolve(strict=False))


def _kill_process_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def _terminate_subprocess_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate a child process group cleanly, escalating to SIGKILL if needed."""
    _kill_process_group(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=1.0)
    except asyncio.TimeoutError:
        _kill_process_group(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()
    except Exception:
        _kill_process_group(proc.pid, signal.SIGKILL)


def _truncate_output(text: str, limit: int = MAX_SHELL_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]", True


class FilesToolProvider:
    """Provides note management, guarded file operations, and bounded shell execution."""

    def __init__(self, settings: Settings, safety_guard: SafetyGuard) -> None:
        self.settings = settings
        self.safety_guard = safety_guard

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="read_note",
                description="Read a Markdown note from Alfred's local notes directory.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Note title."}
                    },
                    "required": ["title"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._read_note,
                data_labels=frozenset({PRIVATE}),
                pre_check=self._pre_check_note,
                summary_builder=lambda args: f"Read note '{args.get('title', '')}'",
            ),
            Tool(
                name="write_note",
                description="Create, overwrite, or append a Markdown note in Alfred's notes directory.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Note title."},
                        "content": {"type": "string", "description": "Markdown content."},
                        "append": {"type": "boolean", "default": False},
                    },
                    "required": ["title", "content"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._write_note,
                approval_scope=self._note_scope,
                pre_check=self._pre_check_note,
                summary_builder=lambda args: (
                    f"{'Append to' if args.get('append') else 'Write'} note "
                    f"'{args.get('title', '')}'"
                ),
            ),
            Tool(
                name="read_file",
                description=(
                    "Read a text, PDF, Word, RTF or OpenDocument file. Protected files are refused. "
                    "Detected "
                    "secrets are replaced with [REDACTED]; if 'redacted' is true, do not write "
                    "the returned content back over the original file."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path to read."},
                        "find": {
                            "type": "string",
                            "description": (
                                "Words to look for. In a long document, returns the parts about "
                                "them instead of the beginning."
                            ),
                        },
                    },
                    "required": ["path"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._read_file,
                data_labels=PRIVATE_AND_UNTRUSTED,
                pre_check=self._pre_check_path,
                sources=self._file_sources,
                summary_builder=lambda args: f"Read file '{args.get('path', '')}'",
            ),
            Tool(
                name="write_file",
                description="Write text content to a file subject to the SafetyGuard path denylist.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Destination file path."},
                        "content": {"type": "string", "description": "Text content to write."},
                        "append": {"type": "boolean", "default": False},
                    },
                    "required": ["path", "content"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._write_file,
                approval_scope=lambda args: folder_scope(str(args["path"])),
                pre_check=self._pre_check_path,
                summary_builder=lambda args: (
                    f"{'Append to' if args.get('append') else 'Write'} file "
                    f"'{args.get('path', '')}'"
                ),
            ),
            Tool(
                name="delete_file",
                description="Delete a file subject to the SafetyGuard path denylist.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path to delete."}
                    },
                    "required": ["path"],
                },
                safety_tier=SafetyTier.CONFIRM,
                destructive=True,
                handler=self._delete_file,
                pre_check=self._pre_check_path,
                summary_builder=lambda args: f"Delete file '{args.get('path', '')}'",
            ),
            Tool(
                name="run_shell",
                description=(
                    "Execute a shell command subject to the SafetyGuard blocklist "
                    "and a 30-second maximum timeout."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Shell command to run."},
                        "cwd": {"type": "string", "description": "Optional working directory."},
                        "timeout": {
                            "type": "number",
                            "description": "Timeout in seconds (max 30).",
                            "default": DEFAULT_SHELL_TIMEOUT_SECONDS,
                        },
                    },
                    "required": ["command"],
                },
                safety_tier=SafetyTier.CONFIRM,
                destructive=True,
                handler=self._run_shell,
                data_labels=PRIVATE_AND_UNTRUSTED,
                approval_scope=self._shell_scope,
                pre_check=self._pre_check_shell,
                summary_builder=lambda args: (
                    f"Run shell command: {str(args.get('command', ''))[:120]}"
                ),
            ),
        ]

    def _note_scope(self, _args: dict[str, Any]) -> ApprovalScope:
        folder = self.settings.notes_dir.expanduser().resolve(strict=False)
        return ApprovalScope("notes", str(folder), f"write notes in {display_path(folder)}")

    def _shell_scope(self, args: dict[str, Any]) -> ApprovalScope | None:
        """Cover only this exact command in this folder; a prefix would allow `cmd; other`."""
        command = str(args["command"])
        if len(command) > _MAX_SAVED_COMMAND_CHARS or not command.isprintable():
            return None
        if self.safety_guard.redact_text(command) != command or deletes_files(command):
            return None
        cwd = _shell_folder(args)
        return ApprovalScope(
            "command",
            json.dumps([command, cwd]),
            f"run exactly `{command}` in {display_path(cwd)}",
        )

    def _pre_check_note(self, args: dict[str, Any]) -> str | None:
        _path, reason = _resolve_note_path(
            self.settings.notes_dir, args.get("title"), self.safety_guard
        )
        return reason or None

    def _pre_check_path(self, args: dict[str, Any]) -> str | None:
        raw_path = args.get("path")
        if not isinstance(raw_path, str):
            return "path must be a string."
        allowed, reason = self.safety_guard.check_path_access(raw_path)
        return None if allowed else reason

    def _pre_check_shell(self, args: dict[str, Any]) -> str | None:
        raw_cmd = args.get("command")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            return "command must be a non-empty string."
        raw_cwd = args.get("cwd")
        if raw_cwd is not None:
            if not isinstance(raw_cwd, str):
                return "cwd must be a string."
            cwd_allowed, cwd_reason = self.safety_guard.check_path_access(raw_cwd)
            if not cwd_allowed:
                return cwd_reason
        allowed, reason = self.safety_guard.check_shell_command(raw_cmd, _shell_folder(args))
        return None if allowed else reason

    def _read_note(self, args: dict[str, Any]) -> dict[str, Any]:
        note_path, reason = _resolve_note_path(
            self.settings.notes_dir, args.get("title"), self.safety_guard
        )
        if note_path is None:
            return {"error": reason, "status": "blocked"}
        if not note_path.exists():
            return {"error": f"Note not found: {args.get('title')}"}
        content = note_path.read_text(encoding="utf-8", errors="replace")
        return {"title": str(args["title"]).strip(), "path": str(note_path), "content": content}

    def _write_note(self, args: dict[str, Any]) -> dict[str, Any]:
        note_path, reason = _resolve_note_path(
            self.settings.notes_dir, args.get("title"), self.safety_guard
        )
        if note_path is None:
            return {"error": reason, "status": "blocked"}
        content = str(args.get("content", ""))
        append = bool(args.get("append", False))
        note_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with note_path.open(mode, encoding="utf-8") as handle:
            handle.write(content)
        return {
            "title": str(args["title"]).strip(),
            "path": str(note_path),
            "bytes_written": len(content.encode("utf-8")),
            "appended": append,
        }

    def _file_sources(self, result: dict[str, Any]) -> list[dict[str, str]]:
        """List a file from the user's search folders. Others, such as code, are not sources."""
        path = Path(result["path"])
        if not is_searchable(path, self.settings):
            return []
        return [{"title": path.name, "path": str(path)}]

    async def _read_document(self, target: Path, find: str) -> dict[str, Any]:
        if target.stat().st_size > MAX_DOCUMENT_BYTES:
            return {"error": f"This is larger than {MAX_DOCUMENT_BYTES // 1_000_000} MB."}
        (document,) = await extract_documents([target])
        if document.problem:
            return {"error": document.problem}
        blocks = redact_document(document, self.safety_guard).blocks
        text, searched = select_text(blocks, find)
        total = sum(len(block) + 2 for block in blocks) - 2
        result: dict[str, Any] = {
            "path": str(target),
            "truncated": total > len(text),
            "redacted": blocks != document.blocks,
        }
        if total > MAX_TEXT_CHARS:
            shown = f"The parts about '{find}' are" if searched else "Only the beginning is"
            result["note"] = f"{shown} shown, of {total:,} characters. Use `find` for another part."
            if find and not searched:
                result["note"] = f"Nothing matched '{find}'. {result['note']}"
        return {**result, "content": text}

    async def _read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        if reason := self._pre_check_path(args):
            return {"error": reason, "status": "blocked"}
        target = Path(str(args["path"])).expanduser().resolve(strict=False)
        if not target.exists():
            return {"error": f"File not found: {target}"}
        if not target.is_file():
            return {"error": f"Path is not a regular file: {target}"}
        find = str(args.get("find") or "")
        if target.suffix.lower() in DOCUMENT_TYPES or find:
            return await self._read_document(target, find)
        with target.open("rb") as handle:
            data = handle.read(MAX_READ_BYTES + 1)
        truncated = len(data) > MAX_READ_BYTES
        if truncated:
            data = data[:MAX_READ_BYTES]
        text = data.decode("utf-8", errors="replace")
        content = self.safety_guard.redact_text(text)
        return {
            "path": str(target),
            "content": content,
            "truncated": truncated,
            "redacted": content != text,
        }

    def _write_file(self, args: dict[str, Any]) -> dict[str, Any]:
        if reason := self._pre_check_path(args):
            return {"error": reason, "status": "blocked"}
        target = Path(str(args["path"])).expanduser().resolve(strict=False)
        content = str(args.get("content", ""))
        append = bool(args.get("append", False))
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with target.open(mode, encoding="utf-8") as handle:
            handle.write(content)
        return {
            "path": str(target),
            "bytes_written": len(content.encode("utf-8")),
            "appended": append,
        }

    def _delete_file(self, args: dict[str, Any]) -> dict[str, Any]:
        if reason := self._pre_check_path(args):
            return {"error": reason, "status": "blocked"}
        raw_target = Path(str(args["path"])).expanduser()
        if not raw_target.exists() and not raw_target.is_symlink():
            return {"error": f"File not found: {raw_target}"}
        if raw_target.is_dir() and not raw_target.is_symlink():
            return {"error": f"Refusing to delete directory: {raw_target}"}
        raw_target.unlink()
        return {"path": str(raw_target.resolve(strict=False)), "deleted": True}

    async def _run_shell(self, args: dict[str, Any]) -> dict[str, Any]:
        if reason := self._pre_check_shell(args):
            return {"error": reason, "status": "blocked"}

        command = str(args["command"])
        raw_timeout = args.get("timeout", DEFAULT_SHELL_TIMEOUT_SECONDS)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            timeout = DEFAULT_SHELL_TIMEOUT_SECONDS
        else:
            timeout = min(max(float(raw_timeout), 0.05), DEFAULT_SHELL_TIMEOUT_SECONDS)

        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=_shell_folder(args),
            start_new_session=True,
        )
        comm_task = asyncio.create_task(proc.communicate())
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                asyncio.shield(comm_task), timeout=timeout
            )
        except asyncio.TimeoutError:
            await _terminate_subprocess_group(proc)
            try:
                stdout_b, stderr_b = await asyncio.wait_for(comm_task, timeout=0.5)
            except Exception:
                if not comm_task.done():
                    comm_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await comm_task
                return {
                    "error": f"Command timed out after {timeout:.2f}s.",
                    "timed_out": True,
                    "stdout": "",
                    "stderr": "",
                }
            stdout_text = self.safety_guard.redact_text(
                stdout_b.decode("utf-8", errors="replace")
            )
            stderr_text = self.safety_guard.redact_text(
                stderr_b.decode("utf-8", errors="replace")
            )
            stdout_trunc, _ = _truncate_output(stdout_text)
            stderr_trunc, _ = _truncate_output(stderr_text)
            return {
                "error": f"Command timed out after {timeout:.2f}s.",
                "timed_out": True,
                "stdout": stdout_trunc,
                "stderr": stderr_trunc,
            }
        except asyncio.CancelledError:
            await _terminate_subprocess_group(proc)
            if not comm_task.done():
                comm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await comm_task
            raise

        stdout_text, out_trunc = _truncate_output(
            self.safety_guard.redact_text(stdout_b.decode("utf-8", errors="replace"))
        )
        stderr_text, err_trunc = _truncate_output(
            self.safety_guard.redact_text(stderr_b.decode("utf-8", errors="replace"))
        )
        return {
            "exit_code": int(proc.returncode or 0),
            "stdout": stdout_text,
            "stderr": stderr_text,
            "timed_out": False,
            "truncated": out_trunc or err_trunc,
        }
