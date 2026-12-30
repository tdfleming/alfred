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
from typing import Any

from pydantic import BaseModel, Field

from alfred.brain.memory import ActionLogEntry, MemoryStore
from alfred.config import Settings

logger = logging.getLogger(__name__)

_GLOB_CHARS = frozenset("*?[")

DEFAULT_DENIED_PATH_PATTERNS: tuple[str, ...] = (
    "~/.ssh/*",
    "~/.aws/*",
    "~/.gnupg/*",
    "~/.config/gh/*",
    "**/.env",
    "**/.env.*",
    "*.pem",
    "*.key",
    "~/Library/Keychains/*",
    "~/Library/Application Support/Google/Chrome/*/Login Data*",
    "~/Library/Application Support/Firefox/Profiles/*/logins.json",
    "~/Library/Safari/*",
)

DEFAULT_BLOCKED_SHELL_PATTERNS: tuple[str, ...] = (
    r"(?i)\bsudo\b",
    r"(?i)\bdoas\b",
    r"(?i)\bsu\b",
    r"rm\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*(?:\s+-[a-zA-Z]+)*\s+[\"']?(?:/|~|\$HOME|\$\{HOME\})",
    r"rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+[\"']?(?:/|~|\$HOME|\$\{HOME\})",
    r"(?i)diskutil\s+erase",
    r"(?i)\bmkfs(?:\.\w+)?\b",
    r"(?i)\bdd\s+if=",
    r"(?i)\b(curl|wget)\b[^|]*\|\s*(?:/\S*/)?(sh|bash|zsh)\b",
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


class ConfirmRequest(BaseModel):
    """Payload emitted when a CONFIRM-tier tool requires explicit user approval."""

    request_id: str
    tool_name: str
    summary: str
    args_redacted: dict[str, Any] = Field(default_factory=dict)
    destructive: bool = False
    expires_at: float


class SafetyGuard:
    """Path, shell command, secret, and argument-redaction policy engine."""

    def __init__(self, settings: Settings) -> None:
        path_patterns = list(
            dict.fromkeys([*DEFAULT_DENIED_PATH_PATTERNS, *settings.safety.denied_path_patterns])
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

    def check_shell_command(self, command: str) -> tuple[bool, str]:
        """Return (allowed, reason) against configured and baseline shell blocklists."""
        if not command:
            return True, ""
        collapsed = re.sub(r"\\\r?\n", "", command)
        for pattern_text, compiled in self._shell_rules:
            if compiled.search(command) or compiled.search(collapsed):
                return False, f"Shell command blocked by safety rule: {pattern_text}"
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
        self._pending: dict[
            str, tuple[asyncio.Future[tuple[bool, str]], ConfirmRequest]
        ] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def _notify_resolved(self, request_id: str, approved: bool, source: str) -> None:
        if self.on_resolved is None:
            return
        try:
            result = self.on_resolved(request_id, approved, source)
        except Exception:
            logger.exception("on_resolved callback failed for %s", request_id)
            return
        if inspect.isawaitable(result):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(self._await_callback(result, request_id))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    @staticmethod
    async def _await_callback(coro: Awaitable[Any], request_id: str) -> None:
        try:
            await coro
        except Exception:
            logger.exception("Async on_resolved callback failed for %s", request_id)

    @staticmethod
    def _set_future_result(
        future: asyncio.Future[tuple[bool, str]], value: tuple[bool, str]
    ) -> None:
        if not future.done():
            future.set_result(value)

    async def request(
        self,
        tool_name: str,
        summary: str,
        args_redacted: dict[str, Any] | None = None,
        destructive: bool = False,
        *,
        request_id: str | None = None,
    ) -> tuple[bool, str]:
        """Register a pending confirmation, notify listeners, and wait for decision/timeout."""
        loop = asyncio.get_running_loop()
        req_id = request_id or uuid.uuid4().hex
        future: asyncio.Future[tuple[bool, str]] = loop.create_future()
        req = ConfirmRequest(
            request_id=req_id,
            tool_name=tool_name,
            summary=summary,
            args_redacted=dict(args_redacted or {}),
            destructive=bool(destructive),
            expires_at=time.time() + self.timeout_seconds,
        )

        with self._lock:
            if req_id in self._pending:
                raise ValueError(f"Confirmation request ID already pending: {req_id}")
            self._pending[req_id] = (future, req)

        if self.on_request is not None:
            try:
                cb_result = self.on_request(req)
                if inspect.isawaitable(cb_result):
                    await cb_result
            except Exception:
                logger.exception("on_request callback failed for %s", req_id)
                with self._lock:
                    removed = self._pending.pop(req_id, None)
                if removed is not None:
                    if not future.done():
                        future.cancel()
                    self._notify_resolved(req_id, False, "error")
                    return False, "error"
                if future.done() and not future.cancelled():
                    return future.result()
                return False, "error"

        try:
            approved, source = await asyncio.wait_for(future, timeout=self.timeout_seconds)
            return approved, source
        except asyncio.TimeoutError:
            with self._lock:
                removed = self._pending.pop(req_id, None)
            if removed is not None:
                if not future.done():
                    future.cancel()
                self._notify_resolved(req_id, False, "timeout")
                return False, "timeout"
            if future.done() and not future.cancelled():
                return future.result()
            return False, "timeout"
        except asyncio.CancelledError:
            with self._lock:
                removed = self._pending.pop(req_id, None)
            if removed is not None:
                if not future.done():
                    future.cancel()
                self._notify_resolved(req_id, False, "cancelled")
            raise

    def resolve(self, request_id: str, approved: bool, source: str = "ui_click") -> bool:
        """Atomically resolve a pending confirmation; return True only for the first writer."""
        with self._lock:
            entry = self._pending.pop(request_id, None)
        if entry is None:
            return False
        future, _req = entry
        if future.done():
            return False

        decision = (bool(approved), source)
        target_loop = future.get_loop()
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is target_loop:
            self._set_future_result(future, decision)
        else:
            target_loop.call_soon_threadsafe(self._set_future_result, future, decision)

        self._notify_resolved(request_id, decision[0], decision[1])
        return True

    def cancel_all(self) -> int:
        """Deny and resolve every pending confirmation request as cancelled."""
        with self._lock:
            items = list(self._pending.items())
            self._pending.clear()

        cancelled_count = 0
        for req_id, (future, _req) in items:
            if future.done():
                continue
            target_loop = future.get_loop()
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is target_loop:
                self._set_future_result(future, (False, "cancelled"))
            else:
                target_loop.call_soon_threadsafe(
                    self._set_future_result, future, (False, "cancelled")
                )
            self._notify_resolved(req_id, False, "cancelled")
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
