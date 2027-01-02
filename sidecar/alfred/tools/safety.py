"""Safety guards, atomic confirmation gate, and dual JSONL+SQLite audit logger."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import BaseModel, Field

from alfred.brain.memory import ActionLogEntry, MemoryStore
from alfred.config import Settings
from alfred.tools.outgoing import REVIEW_SECONDS, InvalidEdit, OutgoingMessage, must_be_read
from alfred.tools.deletes import outside_user_folders, parse_rm
from alfred.tools.off_limits import BLOCKED_COMMANDS

logger = logging.getLogger(__name__)

_GLOB_CHARS = frozenset("*?[")

DEFAULT_DENIED_PATH_PATTERNS: tuple[str, ...] = (
    "~/.ssh/*",
    "~/.aws/*",
    "~/.gnupg/*",
    "~/.config/gh/*",
    "~/.netrc",
    "~/.npmrc",
    "~/.git-credentials",
    "~/.kube/config",
    "~/.docker/config.json",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "~/Library/Keychains/*",
    "~/Library/Application Support/Google/Chrome/*/Login Data*",
    "~/Library/Application Support/Firefox/Profiles/*/logins.json",
    "~/Library/Safari/*",
)

DEFAULT_BLOCKED_SHELL_PATTERNS: tuple[str, ...] = (
    r"(?i)\bsudo\b",
    r"(?i)\bdoas\b",
    r"(?i)\bsu\b",
    r"(?i)diskutil\s+erase",
    r"(?i)\bmkfs(?:\.\w+)?\b",
    r"(?i)\bdd\s+if=",
    r"(?i)\b(curl|wget)\b[^;&\n]*\|\s*(?:/\S*/)?(sh|bash|zsh)\b",
    *BLOCKED_COMMANDS,
)

# Deletes of absolute or home paths, refused unless the command is plain enough to judge.
_DELETE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"rm\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*(?:\s+-[a-zA-Z]+)*\s+[\"']?(?:/|~|\$HOME|\$\{HOME\})",
        r"rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+[\"']?(?:/|~|\$HOME|\$\{HOME\})",
    )
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
            r"(?:.*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----)?",
            re.DOTALL,
        ),
    ),
    (
        "anthropic_api_key",
        re.compile(r"\bsk-ant-(?:api\d+-)?[A-Za-z0-9_-]{16,}\b"),
    ),
    (
        "openai_api_key",
        re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{16,}\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "hyperbox_api_key",
        re.compile(r"\bhbk_[A-Za-z0-9_-]{12,}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    ),
    (
        "generic_api_key",
        re.compile(
            r"(?i)(\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|"
            r"password|client[_-]?secret)\s*[:=]\s*)([\"']?)[A-Za-z0-9._~+/=-]{12,}\2"
        ),
    ),
)

_CREDIT_CARD_RE = re.compile(r"(?<![\dA-Za-z])(?:\d[ -]?){12,18}\d(?![\dA-Za-z])")

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "authorization",
    "cookie",
    "credential",
    "credit_card",
    "card_number",
    "cvv",
    "ssn",
)


def _luhn_valid(digits: str) -> bool:
    """Return True if a digit string passes length, non-zero, and Luhn checks."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    if set(digits) == {"0"}:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        val = int(ch)
        if idx % 2 == 1:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


def _has_glob(text: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in text)


def _lower_parts(path: Path) -> tuple[str, ...]:
    return tuple(part.lower() for part in path.parts)


def _is_relative_parts(candidate: tuple[str, ...], prefix: tuple[str, ...]) -> bool:
    return len(candidate) >= len(prefix) and candidate[: len(prefix)] == prefix


def _resolve_pattern_prefix(expanded: str) -> str:
    """Resolve symlinks on the non-glob static prefix of a path pattern."""
    parts = Path(expanded).parts
    static: list[str] = []
    dynamic: list[str] = []
    in_dynamic = False
    for part in parts:
        if not in_dynamic and not _has_glob(part):
            static.append(part)
        else:
            in_dynamic = True
            dynamic.append(part)
    if not static:
        return expanded
    resolved_static = Path(*static).resolve(strict=False)
    if not dynamic:
        return str(resolved_static)
    return str(resolved_static.joinpath(*dynamic))


@dataclass(frozen=True)
class _CompiledPathRule:
    raw_pattern: str
    is_name_glob: bool
    name_glob: str = ""
    raw_prefix_parts: tuple[str, ...] = ()
    resolved_prefix_parts: tuple[str, ...] = ()
    raw_glob: str = ""
    resolved_glob: str = ""


def _compile_path_rule(pattern: str) -> _CompiledPathRule:
    if pattern.startswith("**/"):
        return _CompiledPathRule(
            raw_pattern=pattern,
            is_name_glob=True,
            name_glob=pattern[3:].lower(),
        )
    if "/" not in pattern:
        return _CompiledPathRule(
            raw_pattern=pattern,
            is_name_glob=True,
            name_glob=pattern.lower(),
        )

    expanded = os.path.expanduser(pattern)
    raw_abs = os.path.abspath(expanded)
    raw_prefix_parts: tuple[str, ...] = ()
    resolved_prefix_parts: tuple[str, ...] = ()

    for suffix in ("/**", "/*"):
        if expanded.endswith(suffix):
            base = expanded[: -len(suffix)]
            if base and not _has_glob(base):
                raw_prefix_parts = _lower_parts(Path(os.path.abspath(base)))
                resolved_prefix_parts = _lower_parts(Path(base).resolve(strict=False))
            break

    resolved_glob = _resolve_pattern_prefix(expanded).lower()
    return _CompiledPathRule(
        raw_pattern=pattern,
        is_name_glob=False,
        raw_prefix_parts=raw_prefix_parts,
        resolved_prefix_parts=resolved_prefix_parts,
        raw_glob=raw_abs.lower(),
        resolved_glob=resolved_glob,
    )


class SafetyTier(str, Enum):
    """Execution risk classification enforced by ToolRegistry."""

    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


class ConfirmOption(BaseModel):
    """A longer-lasting approval the user may choose instead of allowing one call."""

    id: str
    label: str


class ConfirmRequest(BaseModel):
    """Payload emitted when a CONFIRM-tier tool requires explicit user approval."""

    request_id: str
    tool_name: str
    summary: str
    args_redacted: dict[str, Any] = Field(default_factory=dict)
    destructive: bool = False
    expires_at: float
    options: tuple[ConfirmOption, ...] = ()
    # A risk to mention with the request.
    note: str = ""
    # The details must be read in full, so a small popover should not offer approval.
    needs_review: bool = False
    # What a tool is about to send, shown in full instead of `args_redacted`.
    message: OutgoingMessage | None = None


def confirmation_speech(req: ConfirmRequest) -> str:
    """Return what Alfred says aloud when something needs approval."""
    if req.needs_review:
        return f"{req.summary}. Please check it on the screen first. You can say no to cancel."
    note = f"{req.note} " if req.note else ""
    if req.destructive:
        return f"Confirm destructive action: {req.summary}. {note}Say yes confirm or no cancel."
    return f"Confirm {req.summary}. {note}Say allow or deny."


class SafetyGuard:
    """Path, shell command, secret, and argument-redaction policy engine."""

    def __init__(self, settings: Settings) -> None:
        self.reload(settings)

    def reload(self, settings: Settings) -> None:
        """Rebuild the path and shell rules from current settings."""
        path_patterns = list(
            dict.fromkeys(
                [
                    *DEFAULT_DENIED_PATH_PATTERNS,
                    str(settings.mcp_config_path),  # holds MCP server API keys
                    # The model must not edit its own settings or database through file tools.
                    str(settings.user_settings_path),
                    str(settings.resolved_data_dir / "hotkeys.json"),
                    f"{settings.db_path}*",
                    *settings.safety.denied_path_patterns,
                ]
            )
        )
        shell_patterns = list(
            dict.fromkeys(
                [*DEFAULT_BLOCKED_SHELL_PATTERNS, *settings.safety.blocked_shell_patterns]
            )
        )
        self._path_rules = tuple(_compile_path_rule(p) for p in path_patterns)
        self._shell_rules = tuple((p, re.compile(p)) for p in shell_patterns)

    def check_path_access(self, path: str | Path) -> tuple[bool, str]:
        """Return (allowed, reason) after expanding ~, resolving symlinks, and checking rules."""
        raw_str = str(path)
        if not raw_str:
            return False, "Empty path is not allowed."
        if "\x00" in raw_str:
            return False, "Null byte in path is not allowed."

        expanded_str = os.path.expanduser(raw_str)
        raw_path = Path(expanded_str)
        raw_abs = Path(os.path.abspath(expanded_str))
        resolved = raw_path.resolve(strict=False)

        raw_name = raw_path.name.lower()
        resolved_name = resolved.name.lower()
        raw_parts = _lower_parts(raw_abs)
        resolved_parts = _lower_parts(resolved)
        raw_abs_lower = str(raw_abs).lower()
        resolved_lower = str(resolved).lower()

        for rule in self._path_rules:
            if rule.is_name_glob:
                glob = rule.name_glob
                if (
                    fnmatch.fnmatchcase(raw_name, glob)
                    or fnmatch.fnmatchcase(resolved_name, glob)
                    or any(fnmatch.fnmatchcase(part, glob) for part in raw_parts)
                    or any(fnmatch.fnmatchcase(part, glob) for part in resolved_parts)
                ):
                    return False, f"Path denied by pattern '{rule.raw_pattern}'."
            else:
                if rule.resolved_prefix_parts and _is_relative_parts(
                    resolved_parts, rule.resolved_prefix_parts
                ):
                    return False, f"Path denied by pattern '{rule.raw_pattern}'."
                if rule.raw_prefix_parts and _is_relative_parts(
                    raw_parts, rule.raw_prefix_parts
                ):
                    return False, f"Path denied by pattern '{rule.raw_pattern}'."
                if fnmatch.fnmatchcase(resolved_lower, rule.resolved_glob) or fnmatch.fnmatchcase(
                    raw_abs_lower, rule.raw_glob
                ):
                    return False, f"Path denied by pattern '{rule.raw_pattern}'."

        return True, ""

    def _could_contain_protected(self, path: Path) -> bool:
        """Return whether a protected path could be inside this folder."""
        parts = _lower_parts(path)
        for rule in self._path_rules:
            for glob in (rule.raw_glob, rule.resolved_glob):
                glob_parts = Path(glob).parts
                if glob and len(parts) <= len(glob_parts) and all(
                    fnmatch.fnmatchcase(part, pattern)
                    for part, pattern in zip(parts, glob_parts, strict=False)
                ):
                    return True
        return False

    def _check_delete(self, command: str, cwd: str | None) -> tuple[bool | None, str]:
        """Judge a plain `rm` by what it removes: True is acceptable, None is uncertain."""
        rm = parse_rm(command)
        if rm is None:
            return None, ""
        certain = len(rm.targets) == 1
        for target in rm.targets:
            if not os.path.isabs(target) and cwd is None:
                certain = False
                continue
            lexical = Path(os.path.abspath(os.path.join(cwd or "/", target)))
            for path in (lexical, lexical.resolve(strict=False)):
                allowed, reason = self.check_path_access(path)
                if not allowed:
                    return False, f"Not deleting {target}: {reason}"
                problem = outside_user_folders(path)
                if problem is None and self._could_contain_protected(path):
                    problem = "it can contain protected files"
                if problem and rm.recursive:
                    return False, f"Not deleting {target}: {problem}."
                certain = certain and problem is None
        return (True if certain else None), ""

    def check_shell_command(self, command: str, cwd: str | None = None) -> tuple[bool, str]:
        """Return (allowed, reason) against configured and baseline shell blocklists.

        Pass cwd only for a command that runs on this Mac in that folder. Without it, as for
        text sent to a terminal, deletes of absolute and home paths are always refused.
        """
        if not command:
            return True, ""
        collapsed = re.sub(r"\\\r?\n", "", command)
        for pattern_text, compiled in self._shell_rules:
            if compiled.search(command) or compiled.search(collapsed):
                return False, f"Shell command blocked by safety rule: {pattern_text}"

        acceptable, reason = self._check_delete(command, cwd)
        if acceptable is False:
            return False, reason
        if (acceptable is None or cwd is None) and any(
            pattern.search(text) for pattern in _DELETE_PATTERNS for text in (command, collapsed)
        ):
            return False, (
                "This delete is blocked. With run_shell, a plain command naming one folder, "
                "without wildcards or other commands, can be approved."
            )
        return True, ""

    def check_text_for_secrets(self, text: str) -> list[str]:
        """Detect API keys, bearer tokens, private keys, and Luhn-valid credit card numbers."""
        if not text:
            return []
        found: list[str] = []
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                found.append(label)
        for match in _CREDIT_CARD_RE.finditer(text):
            digits = re.sub(r"[ -]", "", match.group(0))
            if _luhn_valid(digits):
                found.append("credit_card")
                break
        return found

    def redact_text(self, text: str) -> str:
        """Replace detected secrets and Luhn-valid credit card numbers with [REDACTED]."""
        if not text:
            return text
        redacted = text
        for label, pattern in _SECRET_PATTERNS:
            if label == "generic_api_key":
                redacted = pattern.sub(r"\g<1>\g<2>[REDACTED]\g<2>", redacted)
            else:
                redacted = pattern.sub("[REDACTED]", redacted)

        def _replace_card(match: re.Match[str]) -> str:
            digits = re.sub(r"[ -]", "", match.group(0))
            return "[REDACTED]" if _luhn_valid(digits) else match.group(0)

        return _CREDIT_CARD_RE.sub(_replace_card, redacted)

    def redact_args(self, args: Any) -> Any:
        """Recursively redact sensitive dictionary keys and embedded secret strings."""
        if isinstance(args, dict):
            cleaned: dict[Any, Any] = {}
            for key, value in args.items():
                key_norm = str(key).lower().replace("-", "_")
                if any(tok in key_norm for tok in _SENSITIVE_KEY_SUBSTRINGS):
                    cleaned[key] = "[REDACTED]"
                else:
                    cleaned[key] = self.redact_args(value)
            return cleaned
        if isinstance(args, list):
            return [self.redact_args(item) for item in args]
        if isinstance(args, tuple):
            return tuple(self.redact_args(item) for item in args)
        if isinstance(args, str):
            return self.redact_text(args)
        return args


ConfirmRequestCallback = Callable[[ConfirmRequest], Awaitable[None] | None]
ConfirmResolvedCallback = Callable[[str, bool, str], Awaitable[None] | None]


class ConfirmDecision(NamedTuple):
    """The response that settled a confirmation request."""

    approved: bool
    source: str
    # Which of the request's options was chosen; None allows only this one call.
    option_id: str | None = None
    # The arguments to use instead, if the user changed them.
    args: dict[str, Any] | None = None


class UnknownConfirmOption(ValueError):
    """A response chose an option that its request did not offer."""


@dataclass
class _PendingEntry:
    future: asyncio.Future[ConfirmDecision]
    request: ConfirmRequest
    decision: ConfirmDecision | None = None
    # Turns the user's changes into arguments, raising InvalidEdit if they can't be used.
    edit: Callable[[dict[str, str]], dict[str, Any]] | None = None


class ConfirmationManager:
    """Atomic first-writer-wins confirmation gate with timeout and bulk cancellation."""

    def __init__(
        self,
        timeout_seconds: float = 60.0,
        on_request: ConfirmRequestCallback | None = None,
        on_resolved: ConfirmResolvedCallback | None = None,
    ) -> None:
        self.timeout_seconds = float(timeout_seconds)
        self.on_request = on_request
        self.on_resolved = on_resolved
        self._lock = threading.Lock()
        self._pending: dict[str, _PendingEntry] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._background_tasks.add(task)

        def _discard(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._background_tasks.discard(done)

        task.add_done_callback(_discard)

    def _claim_or_read(
        self,
        entry: _PendingEntry,
        approved: bool,
        source: str,
    ) -> tuple[bool, ConfirmDecision]:
        """Atomically record decision and pop entry, or return the already-recorded winner."""
        with self._lock:
            if entry.decision is None:
                decision = ConfirmDecision(bool(approved), source)
                entry.decision = decision
                self._pending.pop(entry.request.request_id, None)
                return True, decision
            return False, entry.decision

    def _notify_resolved(
        self,
        request_id: str,
        approved: bool,
        source: str,
        target_loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        if self.on_resolved is None:
            return
        try:
            result = self.on_resolved(request_id, approved, source)
        except Exception:
            logger.exception("on_resolved callback failed for %s", request_id)
            return
        if not inspect.isawaitable(result):
            return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None and (target_loop is None or running_loop is target_loop):
            task = running_loop.create_task(self._await_callback(result, request_id))
            self._track_task(task)
            return

        loop = target_loop or running_loop
        if loop is None or loop.is_closed():
            if inspect.iscoroutine(result):
                result.close()
            return

        def _schedule() -> None:
            if loop.is_closed():
                if inspect.iscoroutine(result):
                    result.close()
                return
            task = loop.create_task(self._await_callback(result, request_id))
            self._track_task(task)

        try:
            loop.call_soon_threadsafe(_schedule)
        except RuntimeError:
            if inspect.iscoroutine(result):
                result.close()

    @staticmethod
    async def _await_callback(coro: Awaitable[Any], request_id: str) -> None:
        try:
            await coro
        except Exception:
            logger.exception("Async on_resolved callback failed for %s", request_id)

    @staticmethod
    def _set_future_result(
        future: asyncio.Future[ConfirmDecision], value: ConfirmDecision
    ) -> None:
        if not future.done():
            future.set_result(value)

    @staticmethod
    def _resolve_future_on_loop(
        target_loop: asyncio.AbstractEventLoop,
        future: asyncio.Future[ConfirmDecision],
        decision: ConfirmDecision,
    ) -> None:
        if target_loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is target_loop:
            ConfirmationManager._set_future_result(future, decision)
        else:
            try:
                target_loop.call_soon_threadsafe(
                    ConfirmationManager._set_future_result, future, decision
                )
            except RuntimeError:
                # Target event loop closed between is_closed() check and scheduling.
                pass

    async def request(
        self,
        tool_name: str,
        summary: str,
        args_redacted: dict[str, Any] | None = None,
        destructive: bool = False,
        *,
        request_id: str | None = None,
    ) -> tuple[bool, str]:
        """Ask for approval of one call and return (approved, source)."""
        decision = await self.request_decision(
            tool_name, summary, args_redacted, destructive, request_id=request_id
        )
        return decision.approved, decision.source

    async def request_decision(
        self,
        tool_name: str,
        summary: str,
        args_redacted: dict[str, Any] | None = None,
        destructive: bool = False,
        *,
        request_id: str | None = None,
        options: tuple[ConfirmOption, ...] = (),
        note: str = "",
        needs_review: bool = False,
        message: OutgoingMessage | None = None,
        edit: Callable[[dict[str, str]], dict[str, Any]] | None = None,
    ) -> ConfirmDecision:
        """Register a pending confirmation, notify listeners, and wait for decision/timeout."""
        loop = asyncio.get_running_loop()
        req_id = request_id or uuid.uuid4().hex
        timeout = self.timeout_seconds
        if message is not None:
            timeout = max(timeout, REVIEW_SECONDS)
        future: asyncio.Future[ConfirmDecision] = loop.create_future()
        req = ConfirmRequest(
            request_id=req_id,
            tool_name=tool_name,
            summary=summary,
            args_redacted=dict(args_redacted or {}),
            destructive=bool(destructive),
            expires_at=time.time() + timeout,
            options=options,
            note=note,
            needs_review=needs_review or (message is not None and must_be_read(message)),
            message=message,
        )
        entry = _PendingEntry(future=future, request=req, edit=edit)

        with self._lock:
            if req_id in self._pending:
                raise ValueError(f"Confirmation request ID already pending: {req_id}")
            self._pending[req_id] = entry

        if self.on_request is not None:
            try:
                cb_result = self.on_request(req)
                if inspect.isawaitable(cb_result):
                    await cb_result
            except asyncio.CancelledError:
                won, _ = self._claim_or_read(entry, False, "cancelled")
                if won:
                    if not entry.future.done():
                        entry.future.cancel()
                    self._notify_resolved(req_id, False, "cancelled", loop)
                raise
            except Exception:
                logger.exception("on_request callback failed for %s", req_id)
                won, final_decision = self._claim_or_read(entry, False, "error")
                if won:
                    if not entry.future.done():
                        entry.future.cancel()
                    self._notify_resolved(req_id, False, "error", loop)
                return final_decision

        try:
            # Shield entry.future so wait_for timeout/cancellation never completes it
            # out from under self._lock; only the single winning claim resolves state.
            return await asyncio.wait_for(
                asyncio.shield(entry.future), timeout=timeout
            )
        except asyncio.TimeoutError:
            won, final_decision = self._claim_or_read(entry, False, "timeout")
            if won:
                if not entry.future.done():
                    entry.future.cancel()
                self._notify_resolved(req_id, False, "timeout", loop)
            return final_decision
        except asyncio.CancelledError:
            won, _ = self._claim_or_read(entry, False, "cancelled")
            if won:
                if not entry.future.done():
                    entry.future.cancel()
                self._notify_resolved(req_id, False, "cancelled", loop)
            raise

    def resolve(
        self,
        request_id: str,
        approved: bool,
        source: str = "ui_click",
        option_id: str | None = None,
        edits: dict[str, str] | None = None,
    ) -> bool:
        """Atomically resolve a pending confirmation; return True only for the first writer.

        Raises UnknownConfirmOption or InvalidEdit, leaving the request pending, if option_id was
        not offered or the edits can't be used. Voice can't approve what has to be read.
        """
        with self._lock:
            entry = self._pending.get(request_id)
            if entry is None or entry.decision is not None:
                return False
            offered = {option.id for option in entry.request.options}
            if option_id is not None and (not approved or option_id not in offered):
                raise UnknownConfirmOption(f"Option not offered for this request: {option_id}")
            if approved and source == "voice" and entry.request.needs_review:
                return False
            args = None
            if approved and edits:
                if entry.edit is None:
                    raise InvalidEdit("This request can't be changed.")
                args = entry.edit(edits)
            decision = ConfirmDecision(bool(approved), source, option_id, args)
            entry.decision = decision
            self._pending.pop(request_id, None)

        target_loop = entry.future.get_loop()
        self._resolve_future_on_loop(target_loop, entry.future, decision)
        self._notify_resolved(request_id, decision[0], decision[1], target_loop)
        return True

    def cancel_all(self) -> int:
        """Deny and resolve every pending confirmation request as cancelled."""
        with self._lock:
            items: list[_PendingEntry] = []
            for entry in self._pending.values():
                if entry.decision is None:
                    entry.decision = ConfirmDecision(False, "cancelled")
                    items.append(entry)
            self._pending.clear()

        cancelled_count = 0
        for entry in items:
            target_loop = entry.future.get_loop()
            decision = entry.decision or ConfirmDecision(False, "cancelled")
            self._resolve_future_on_loop(target_loop, entry.future, decision)
            self._notify_resolved(
                entry.request.request_id, decision[0], decision[1], target_loop
            )
            cancelled_count += 1
        return cancelled_count


class AuditLogger:
    """Dual JSONL file and SQLite ActionLogEntry audit logger with secret redaction."""

    def __init__(
        self,
        log_path: Path,
        memory: MemoryStore,
        safety_guard: SafetyGuard | None = None,
    ) -> None:
        self.log_path = Path(log_path)
        self.memory = memory
        self.safety_guard = safety_guard or SafetyGuard(Settings())
        self._file_lock = threading.Lock()

    def record(
        self,
        *,
        tool_name: str,
        safety_tier: SafetyTier | str,
        decision: str,
        status: str,
        duration_ms: int,
        args: dict[str, Any] | None = None,
        summary: str = "",
    ) -> ActionLogEntry:
        """Redact arguments and summary, persist to SQLite, and append to JSONL log."""
        tier_str = safety_tier.value if isinstance(safety_tier, SafetyTier) else str(safety_tier)
        redacted_args = self.safety_guard.redact_args(args or {})
        if not isinstance(redacted_args, dict):
            redacted_args = {"value": redacted_args}
        redacted_summary = self.safety_guard.redact_text(summary)

        entry = ActionLogEntry(
            tool_name=tool_name,
            safety_tier=tier_str,
            decision=decision,
            status=status,
            duration_ms=max(0, int(duration_ms)),
            args_redacted=redacted_args,
            summary=redacted_summary,
        )
        stored = self.memory.record_action(entry)

        line = json.dumps(stored.model_dump(), ensure_ascii=False) + "\n"
        with self._file_lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        return stored
