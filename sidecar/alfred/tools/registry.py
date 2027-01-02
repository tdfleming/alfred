"""Tool abstraction, plugin discovery, OpenAI schema export, and gated execution."""

from __future__ import annotations

import asyncio
import difflib
import importlib.util
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from alfred.tools.approvals import (
    PRIVATE_AND_UNTRUSTED,
    UNTRUSTED,
    ApprovalScope,
    ApprovalStore,
    ApprovalVerdict,
)
from alfred.tools.arguments import check_arguments
from alfred.tools.outgoing import (
    CardKind,
    InvalidEdit,
    OutgoingMessage,
    addresses,
    apply_edits,
    describe_message,
    reports_error,
    with_changes,
)
from alfred.tools.services import Services
from alfred.tools.safety import AuditLogger, ConfirmationManager, SafetyGuard, SafetyTier

if TYPE_CHECKING:
    from alfred.tools.mac_apps import MacApps
    from alfred.tools.websites import Websites

logger = logging.getLogger(__name__)

# Addresses that messages were sent to, newest last.
_RECIPIENTS_KEY = "message_recipients"
_MAX_RECIPIENTS = 2_000


@dataclass(frozen=True)
class CallContext:
    """What a tool call is part of, for the few tools whose behavior depends on it."""

    session_id: str | None = None
    user_text: str = ""


current_call: ContextVar[CallContext] = ContextVar("current_call", default=CallContext())

@dataclass(frozen=True)
class Turn:
    """One message from the user and everything Alfred does about it."""

    id: str = ""
    session_id: str | None = None


current_turn: ContextVar[Turn] = ContextVar("current_turn", default=Turn())


@dataclass
class StepReport:
    """What really happened in one tool call, for the chat to keep with it."""

    summary: str = ""
    # As in the action log.
    decision: str = ""
    # How long the tool ran, without the time the user took to decide.
    duration_ms: int | None = None
    # The arguments after the user's changes, if there were any.
    changed_args: dict[str, Any] | None = None


# Filled in by the registry, for whoever set it.
current_step: ContextVar[StepReport | None] = ContextVar("current_step", default=None)


@dataclass(frozen=True)
class Preview:
    """What a call would really do, worked out just before asking, and how to change it."""

    message: OutgoingMessage
    # Returns new arguments with the user's changes, or raises InvalidEdit.
    edit: Callable[[dict[str, str]], dict[str, Any]]


_OUTSIDE_NOTE = (
    "This chat has read outside content, which can hide instructions. Check that this is really "
    "what you want."
)


@dataclass(frozen=True)
class Tool:
    """Declarative tool definition registered with ToolRegistry."""

    name: str
    description: str
    parameters: dict[str, Any]
    safety_tier: SafetyTier
    handler: Callable[[dict[str, Any]], Any]
    destructive: bool = False
    # Accept arguments missing from `parameters`, for schemas written by someone else.
    allow_unknown_args: bool = False
    summary_builder: Callable[[dict[str, Any]], str] | None = None
    pre_check: Callable[[dict[str, Any]], str | None] | None = None
    # Escalates an otherwise SAFE call to CONFIRM based on its arguments.
    confirm_when: Callable[[dict[str, Any]], bool] | None = None
    # What approving this call could cover later. None means approval is always for one call.
    approval_scope: Callable[[dict[str, Any]], ApprovalScope | None] | None = None
    # A risk to show whenever this tool asks for approval.
    approval_note: str | Callable[[dict[str, Any]], str] = ""
    # Kinds of data this tool's results bring into the chat.
    data_labels: frozenset[str] = frozenset()
    # Lists the pages or files behind a successful result: a `title` with a `url` or `path`.
    # One with a `name` is listed only if the reply mentions it, or if it is the first. Its `page`
    # is shown if the reply gives it.
    sources: Callable[[dict[str, Any]], list[dict[str, str]]] | None = None
    # Whether the chat keeps a shortened copy of the result for later turns.
    keep_result: bool = True
    # Whether the model is told about this tool now. None means always.
    available: Callable[[], bool] | None = None
    # Given the arguments and the user's message, whether this call can send data to the web
    # that the user did not write themselves.
    sends_out: Callable[[dict[str, Any], str], bool] | None = None
    # Given the same, whether this call must ask in a chat that has read outside content.
    asks_after_outside: Callable[[dict[str, Any], str], bool] | None = None
    # How to show everything this would send or save before it is approved.
    card: CardKind | None = None
    # Works out the card instead, for a tool whose arguments alone don't show what it would do.
    # Returns why it can't be done if so, and then the user isn't asked.
    preview: Callable[[dict[str, Any]], Awaitable[Preview | str]] | None = None
    # Told when the user says no, or doesn't answer.
    on_denied: Callable[[], None] | None = None
    # What the action log records instead of the arguments.
    log_args: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # The results show something that keeps changing, such as an open page. A turn that uses it
    # gets more steps, and older results are dropped once they take up too much room.
    live_view: bool = False

    def to_openai_schema(self) -> dict[str, Any]:
        """Serialize this tool into OpenAI function-calling schema format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@runtime_checkable
class ToolProvider(Protocol):
    """Protocol implemented by built-in and plugin tool modules."""

    def get_tools(self) -> list[Tool]:
        """Return the tools exposed by this provider."""
        ...


class ToolRegistry:
    """Registers tools/plugins and executes them under uniform safety gating and auditing."""

    def __init__(
        self,
        safety_guard: SafetyGuard,
        confirm_mgr: ConfirmationManager,
        audit_logger: AuditLogger,
        approvals: ApprovalStore | None = None,
    ) -> None:
        self.safety_guard = safety_guard
        self.confirm_mgr = confirm_mgr
        self.audit_logger = audit_logger
        self.approvals = approvals
        self._tools: dict[str, Tool] = {}
        self.services: Services | None = None
        self.websites: Websites | None = None
        self.mac_apps: MacApps | None = None

    @property
    def tools(self) -> dict[str, Tool]:
        """Return a shallow copy of registered tools keyed by name."""
        return dict(self._tools)

    def register_tool(self, tool: Tool) -> None:
        """Register a single tool, rejecting duplicate names."""
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def unregister_tool(self, name: str) -> bool:
        """Remove a registered tool by name; return True if it existed."""
        return self._tools.pop(name, None) is not None

    def register_provider(self, provider: ToolProvider) -> list[str]:
        """Register every tool returned by a ToolProvider and return their names."""
        registered: list[str] = []
        for tool in provider.get_tools():
            self.register_tool(tool)
            registered.append(tool.name)
        return registered

    def discover_plugins(self, plugins_dir: Path) -> list[str]:
        """Load plugins/*.py modules exporting get_provider() and register their tools."""
        root = Path(plugins_dir)
        if not root.exists() or not root.is_dir():
            return []

        loaded: list[str] = []
        for path in sorted(root.glob("*.py")):
            if path.name.startswith("_"):
                continue
            module_name = f"alfred_plugin_{path.stem}"
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                logger.warning("Skipping plugin with invalid import spec: %s", path)
                continue
            try:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                get_provider = getattr(module, "get_provider", None)
                if not callable(get_provider):
                    logger.warning("Plugin %s does not export callable get_provider()", path)
                    continue
                provider = get_provider()
                loaded.extend(self.register_provider(provider))
            except Exception:
                logger.exception("Failed to load plugin: %s", path)
        return loaded

    def openai_schemas(self) -> list[dict[str, Any]]:
        """Export OpenAI tool schemas for the registered tools that are available now."""
        return [
            tool.to_openai_schema()
            for tool in self._tools.values()
            if tool.available is None or tool.available()
        ]

    @staticmethod
    def _build_summary(tool: Tool, args: dict[str, Any]) -> str:
        if tool.summary_builder is None:
            return tool.name
        try:
            built = tool.summary_builder(args)
            return built if isinstance(built, str) and built.strip() else tool.name
        except Exception:
            return tool.name

    @staticmethod
    def _note(tool: Tool, args: dict[str, Any]) -> str:
        if isinstance(tool.approval_note, str):
            return tool.approval_note
        return tool.approval_note(args)

    @staticmethod
    def _effective_tier(tool: Tool, args: dict[str, Any]) -> SafetyTier:
        """Return the tier for this call, failing closed if confirm_when raises."""
        if tool.safety_tier != SafetyTier.SAFE or tool.confirm_when is None:
            return tool.safety_tier
        try:
            needs_confirm = tool.confirm_when(args)
        except Exception:
            logger.exception("confirm_when failed for %s; requiring confirmation", tool.name)
            needs_confirm = True
        return SafetyTier.CONFIRM if needs_confirm else SafetyTier.SAFE

    def _judge(
        self,
        tool: Tool,
        args: dict[str, Any],
        tier: SafetyTier,
        session_id: str | None,
        user_text: str,
    ) -> tuple[ApprovalVerdict, ApprovalScope | None]:
        """Apply saved rules and the chat's marks, asking if they cannot be evaluated."""
        try:
            outside = (
                session_id is not None
                and tool.asks_after_outside is not None
                and tool.asks_after_outside(args, user_text)
                and UNTRUSTED in self.audit_logger.memory.get_data_labels(session_id)
            )
            ask_outside = ApprovalVerdict("ask", note=_OUTSIDE_NOTE, needs_review=True)
            if self.approvals is None:
                if outside:
                    return ask_outside, None
                if tier == SafetyTier.SAFE:
                    return ApprovalVerdict("run", "auto_allowed"), None
                return ApprovalVerdict("ask"), None
            scope = tool.approval_scope(args) if tool.approval_scope is not None else None
            may_leak = (
                session_id is not None
                and tool.sends_out is not None
                and tool.sends_out(args, user_text)
                and self.audit_logger.memory.get_data_labels(session_id) >= PRIVATE_AND_UNTRUSTED
            )
            verdict = self.approvals.evaluate(
                tool.name, tier, scope, session_id, may_leak=may_leak
            )
            if outside and verdict.action != "deny":
                return ask_outside, None
            return verdict, scope
        except Exception:
            logger.exception("Approval rules failed for %s; asking instead", tool.name)
            return ApprovalVerdict("ask"), None

    @staticmethod
    def _scope_changed(tool: Tool, args: dict[str, Any], approved: ApprovalScope | None) -> bool:
        """Return whether a call now affects something other than what the card named."""
        if approved is None or tool.approval_scope is None:
            return False
        try:
            return tool.approval_scope(args) != approved
        except Exception:
            logger.exception("Could not recheck the approved scope for %s", tool.name)
            return True

    def _remember_choice(
        self, tool: Tool, option_id: str, scope: ApprovalScope | None, session_id: str | None
    ) -> None:
        if self.approvals is None or scope is None:
            return
        try:
            self.approvals.remember(option_id, tool.name, scope, session_id)
        except Exception:
            # The user approved this call, so it still runs. The next one asks again.
            logger.exception("Could not save the approval for %s", tool.name)

    def _known_recipients(self) -> list[str]:
        try:
            saved = json.loads(self.audit_logger.memory.get_kv(_RECIPIENTS_KEY) or "[]")
        except ValueError:
            saved = []
        return [item for item in saved if isinstance(item, str)] if isinstance(saved, list) else []

    def _remember_recipients(self, args: dict[str, Any]) -> None:
        """Note who was sent something, so that a new address stands out next time."""
        try:
            known = self._known_recipients()
            if new := [address for address in addresses(args) if address not in known]:
                kept = [*known, *new][-_MAX_RECIPIENTS:]
                self.audit_logger.memory.set_kv(_RECIPIENTS_KEY, json.dumps(kept))
        except Exception:
            # It has been sent, so this must not look like a failure.
            logger.exception("Could not remember who was written to")

    def _describe_message(self, tool: Tool, args: dict[str, Any]) -> OutgoingMessage | None:
        if tool.card is None:
            return None
        return describe_message(
            args,
            known=set(self._known_recipients()),
            has_secret=lambda text: self.safety_guard.redact_text(text) != text,
            kind=tool.card,
        )

    def _edited_args(
        self, tool: Tool, apply: Callable[[dict[str, str]], dict[str, Any]], edits: dict[str, str]
    ) -> dict[str, Any]:
        """Apply the user's changes, with the same checks the call passed before."""
        changed, problems = check_arguments(
            tool.parameters, apply(edits), allow_unknown=tool.allow_unknown_args
        )
        if not problems and tool.pre_check is not None and (reason := tool.pre_check(changed)):
            problems = [str(reason)]
        if problems:
            raise InvalidEdit("; ".join(problems))
        return changed

    @staticmethod
    def _elapsed_ms(start: float) -> int:
        return int((time.monotonic() - start) * 1000)

    def describe_call(self, name: str, args: dict[str, Any]) -> str:
        """Return what a call is about to do, for the window."""
        tool = self._tools.get(name)
        return self.safety_guard.redact_text(self._build_summary(tool, args)) if tool else name

    def _record(self, **entry: Any) -> None:
        """Write to the action log, and tell the chat what was decided."""
        saved = self.audit_logger.record(**entry)
        if (step := current_step.get()) is not None:
            step.summary, step.decision = saved.summary, saved.decision

    async def execute(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        user_text: str = "",
    ) -> str:
        """Execute a tool under safety tier checks, timing, error containment, and auditing."""
        start = time.monotonic()
        call_args = args if isinstance(args, dict) else {}
        tool = self._tools.get(name)

        if tool is None:
            self._record(
                tool_name=name,
                safety_tier="unknown",
                decision="unknown_tool",
                status="error",
                duration_ms=self._elapsed_ms(start),
                args=call_args,
                summary=f"Unknown tool: {name}",
            )
            similar = difflib.get_close_matches(name, self._tools, n=3)
            hint = f" Did you mean {' or '.join(similar)}?" if similar else ""
            return json.dumps({"error": f"Unknown tool: {name}.{hint}"})

        if tool.available is not None and not tool.available():
            # The model can remember a tool that has since been turned off.
            return json.dumps(
                {"error": f"{name} is turned off in Settings now.", "status": "unavailable"}
            )

        log_args = tool.log_args or (lambda given: given)

        # Checked before asking for approval, so the user never approves a call that can't work.
        call_args, problems = check_arguments(
            tool.parameters, call_args, allow_unknown=tool.allow_unknown_args
        )
        if problems:
            explanation = self.safety_guard.redact_text("; ".join(problems))
            self._record(
                tool_name=tool.name,
                safety_tier=tool.safety_tier,
                decision="invalid_arguments",
                status="error",
                duration_ms=self._elapsed_ms(start),
                args=log_args(call_args),
                summary=f"{tool.name} (invalid arguments: {explanation})",
            )
            return json.dumps(
                {
                    "error": f"Nothing was done. Fix these arguments and try again: {explanation}.",
                    "status": "invalid_arguments",
                }
            )

        summary = self._build_summary(tool, call_args)
        step = current_step.get()
        if step is not None:
            step.summary = self.safety_guard.redact_text(summary)
        tier = self._effective_tier(tool, call_args)

        if tier == SafetyTier.BLOCKED:
            self._record(
                tool_name=tool.name,
                safety_tier=tier,
                decision="blocked",
                status="blocked",
                duration_ms=self._elapsed_ms(start),
                args=log_args(call_args),
                summary=summary,
            )
            return json.dumps({"error": f"Tool '{tool.name}' is blocked by safety policy."})

        if tool.pre_check is not None:
            try:
                block_reason = tool.pre_check(call_args)
            except Exception as exc:
                block_reason = f"Safety pre-check failed: {type(exc).__name__}: {exc}"
            if block_reason:
                redacted_reason = self.safety_guard.redact_text(str(block_reason))
                self._record(
                    tool_name=tool.name,
                    safety_tier=tier,
                    decision="blocked",
                    status="blocked",
                    duration_ms=self._elapsed_ms(start),
                    args=log_args(call_args),
                    summary=f"{summary} (blocked: {redacted_reason})",
                )
                return json.dumps({"error": redacted_reason, "status": "blocked"})

        verdict, scope = self._judge(tool, call_args, tier, session_id, user_text)
        decision = verdict.decision
        if verdict.action == "deny":
            self._record(
                tool_name=tool.name,
                safety_tier=tier,
                decision=f"denied:{decision}",
                status="denied",
                duration_ms=self._elapsed_ms(start),
                args=log_args(call_args),
                summary=summary,
            )
            return json.dumps(
                {"error": "The user's saved rules do not allow this action.", "status": "denied"}
            )

        edited_from: dict[str, Any] | None = None
        if verdict.action == "ask":
            redacted_args = self.safety_guard.redact_args(call_args)
            redacted_summary = self.safety_guard.redact_text(summary)
            message = self._describe_message(tool, call_args)
            change = partial(apply_edits, call_args, message) if message is not None else None
            if tool.preview is not None:
                try:
                    found = await tool.preview(call_args)
                except Exception as exc:
                    logger.exception("Could not prepare the card for %s", tool.name)
                    found = f"The request could not be prepared ({type(exc).__name__})."
                if isinstance(found, str):
                    return json.dumps({"error": found, "status": "not_ready"}, ensure_ascii=False)
                message, change = found.message, found.edit
            approved, source, option_id, edited = await self.confirm_mgr.request_decision(
                tool_name=tool.name,
                summary=message.headline if message is not None else redacted_summary,
                args_redacted=redacted_args if isinstance(redacted_args, dict) else {},
                destructive=tool.destructive,
                options=verdict.options,
                note=" ".join(filter(None, (verdict.note, self._note(tool, call_args)))),
                needs_review=verdict.needs_review,
                message=message,
                edit=partial(self._edited_args, tool, change) if change is not None else None,
            )
            original_args = call_args
            if edited is not None:
                call_args = edited
            if approved and self._scope_changed(tool, call_args, scope):
                approved, source = False, "target_changed"
            if not approved:
                if tool.on_denied is not None and source != "target_changed":
                    tool.on_denied()
                status = source if source in {"timeout", "cancelled"} else "denied"
                self._record(
                    tool_name=tool.name,
                    safety_tier=tier,
                    decision=f"denied:{source}",
                    status=status,
                    duration_ms=self._elapsed_ms(start),
                    args=log_args(call_args),
                    summary=summary,
                )
                return json.dumps({"error": f"Action denied ({source}).", "status": status})
            decision = f"approved:{source}"
            if option_id is not None:
                self._remember_choice(tool, option_id, verdict.scope, session_id)
                decision += f":{option_id}"
            if call_args != original_args:
                decision += ":edited"
                edited_from = original_args
                # It may name something the user has just changed, such as who a message is for.
                summary = self._build_summary(tool, call_args)
                if step is not None:
                    step.changed_args = call_args

        try:
            if session_id is not None and tool.data_labels:
                # Recorded first, so a result can never arrive in a chat that isn't labeled.
                self.audit_logger.memory.add_data_labels(session_id, tool.data_labels)
            token = current_call.set(CallContext(session_id, user_text))
            began = time.monotonic()
            try:
                raw_result = tool.handler(call_args)
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result
            finally:
                current_call.reset(token)
                if step is not None:
                    step.duration_ms = self._elapsed_ms(began)
            if isinstance(raw_result, str):
                serialized = raw_result
            else:
                serialized = json.dumps(raw_result, ensure_ascii=False, default=str)
            if tool.card == "send" and not reports_error(serialized):
                self._remember_recipients(call_args)
            if edited_from is not None:
                serialized = with_changes(serialized, edited_from, call_args)
        except asyncio.CancelledError:
            self._record(
                tool_name=tool.name,
                safety_tier=tier,
                decision=decision,
                status="cancelled",
                duration_ms=self._elapsed_ms(start),
                args=log_args(call_args),
                summary=f"{summary} (cancelled)",
            )
            raise
        except Exception as exc:
            error_msg = self.safety_guard.redact_text(
                f"Tool '{tool.name}' failed: {type(exc).__name__}: {exc}"
            )
            self._record(
                tool_name=tool.name,
                safety_tier=tier,
                decision=decision,
                status="error",
                duration_ms=self._elapsed_ms(start),
                args=log_args(call_args),
                summary=f"{summary} (error: {type(exc).__name__}: {exc})",
            )
            return json.dumps({"error": error_msg})

        self._record(
            tool_name=tool.name,
            safety_tier=tier,
            decision=decision,
            status="ok",
            duration_ms=self._elapsed_ms(start),
            args=log_args(call_args),
            summary=summary,
        )
        return serialized
