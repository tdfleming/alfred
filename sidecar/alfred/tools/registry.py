"""Tool abstraction, plugin discovery, OpenAI schema export, and gated execution."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from alfred.tools.safety import AuditLogger, ConfirmationManager, SafetyGuard, SafetyTier

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Tool:
    """Declarative tool definition registered with ToolRegistry."""

    name: str
    description: str
    parameters: dict[str, Any]
    safety_tier: SafetyTier
    handler: Callable[[dict[str, Any]], Any]
    destructive: bool = False
    summary_builder: Callable[[dict[str, Any]], str] | None = None
    pre_check: Callable[[dict[str, Any]], str | None] | None = None
    # Escalates an otherwise SAFE call to CONFIRM based on its arguments.
    confirm_when: Callable[[dict[str, Any]], bool] | None = None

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
    ) -> None:
        self.safety_guard = safety_guard
        self.confirm_mgr = confirm_mgr
        self.audit_logger = audit_logger
        self._tools: dict[str, Tool] = {}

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
        """Export OpenAI tool schemas for all registered tools."""
        return [tool.to_openai_schema() for tool in self._tools.values()]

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

    @staticmethod
    def _elapsed_ms(start: float) -> int:
        return int((time.monotonic() - start) * 1000)

    async def execute(self, name: str, args: dict[str, Any] | None = None) -> str:
        """Execute a tool under safety tier checks, timing, error containment, and auditing."""
        start = time.monotonic()
        call_args = args if isinstance(args, dict) else {}
        tool = self._tools.get(name)

        if tool is None:
            self.audit_logger.record(
                tool_name=name,
                safety_tier="unknown",
                decision="unknown_tool",
                status="error",
                duration_ms=self._elapsed_ms(start),
                args=call_args,
                summary=f"Unknown tool: {name}",
            )
            return json.dumps({"error": f"Unknown tool: {name}"})

        summary = self._build_summary(tool, call_args)
        tier = self._effective_tier(tool, call_args)

        if tier == SafetyTier.BLOCKED:
            self.audit_logger.record(
                tool_name=tool.name,
                safety_tier=tier,
                decision="blocked",
                status="blocked",
                duration_ms=self._elapsed_ms(start),
                args=call_args,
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
                self.audit_logger.record(
                    tool_name=tool.name,
                    safety_tier=tier,
                    decision="blocked",
                    status="blocked",
                    duration_ms=self._elapsed_ms(start),
                    args=call_args,
                    summary=f"{summary} (blocked: {redacted_reason})",
                )
                return json.dumps({"error": redacted_reason, "status": "blocked"})

        if tier == SafetyTier.CONFIRM:
            redacted_args = self.safety_guard.redact_args(call_args)
            redacted_summary = self.safety_guard.redact_text(summary)
            approved, source = await self.confirm_mgr.request(
                tool_name=tool.name,
                summary=redacted_summary,
                args_redacted=redacted_args if isinstance(redacted_args, dict) else {},
                destructive=tool.destructive,
            )
            if not approved:
                status = (
                    "timeout"
                    if source == "timeout"
                    else "cancelled"
                    if source == "cancelled"
                    else "denied"
                )
                self.audit_logger.record(
                    tool_name=tool.name,
                    safety_tier=tier,
                    decision=f"denied:{source}",
                    status=status,
                    duration_ms=self._elapsed_ms(start),
                    args=call_args,
                    summary=summary,
                )
                return json.dumps({"error": f"Action denied ({source}).", "status": status})
            decision = f"approved:{source}"
        else:
            decision = "auto_allowed"

        try:
            raw_result = tool.handler(call_args)
            if inspect.isawaitable(raw_result):
                raw_result = await raw_result
            if isinstance(raw_result, str):
                serialized = raw_result
            else:
                serialized = json.dumps(raw_result, ensure_ascii=False, default=str)
        except asyncio.CancelledError:
            self.audit_logger.record(
                tool_name=tool.name,
                safety_tier=tier,
                decision=decision,
                status="cancelled",
                duration_ms=self._elapsed_ms(start),
                args=call_args,
                summary=f"{summary} (cancelled)",
            )
            raise
        except Exception as exc:
            error_msg = self.safety_guard.redact_text(
                f"Tool '{tool.name}' failed: {type(exc).__name__}: {exc}"
            )
            self.audit_logger.record(
                tool_name=tool.name,
                safety_tier=tier,
                decision=decision,
                status="error",
                duration_ms=self._elapsed_ms(start),
                args=call_args,
                summary=f"{summary} (error: {type(exc).__name__}: {exc})",
            )
            return json.dumps({"error": error_msg})

        self.audit_logger.record(
            tool_name=tool.name,
            safety_tier=tier,
            decision=decision,
            status="ok",
            duration_ms=self._elapsed_ms(start),
            args=call_args,
            summary=summary,
        )
        return serialized
