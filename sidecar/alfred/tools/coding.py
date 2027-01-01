"""Coding agent dispatcher (agy & claude) with async job tracking and Rex handoff."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from alfred.brain.memory import CodingJobRecord, MemoryStore
from alfred.config import Settings
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, ApprovalScope, display_path
from alfred.tools.registry import Tool
from alfred.tools.rex import RexClient, RexError, build_tool_env
from alfred.tools.safety import SafetyGuard, SafetyTier

logger = logging.getLogger(__name__)

_SUBPROCESS_STREAM_LIMIT = 8 * 1024 * 1024
# Together these must stay under the desktop shell's 2s /api/stop timeout.
_EMERGENCY_GRACE_SECONDS = 0.5
_EMERGENCY_SETTLE_SECONDS = 0.75
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out"})
_ACTIVE_PROJECT_KEY = "active_project"
_VALID_AGENTS = frozenset({"agy", "claude"})
_CLOUD_NOTE = "Files from this project may be sent to the agent's cloud service."

JobUpdateCallback = Callable[[CodingJobRecord, bool], Awaitable[None] | None]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_agent_name(agent: str | None, settings: Settings) -> Literal["agy", "claude"]:
    """Validate and normalize the requested coding agent name, defaulting from settings."""
    raw = (agent or settings.coding.default_agent or "agy").strip().lower()
    if raw not in _VALID_AGENTS:
        raise ValueError(f"Unsupported coding agent {agent!r}; expected 'agy' or 'claude'.")
    return raw  # type: ignore[return-value]


def resolve_agent_binary(agent: str, settings: Settings) -> str | None:
    """Locate the executable path for 'agy' or 'claude'."""
    configured = (
        settings.coding.agy_binary if agent == "agy" else settings.coding.claude_binary
    )
    if configured and configured.strip():
        candidate = Path(configured.strip()).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None

    which_match = shutil.which(agent)
    if which_match:
        return which_match

    for fallback in (
        Path(f"~/.local/bin/{agent}").expanduser(),
        Path(f"/opt/homebrew/bin/{agent}"),
        Path(f"/usr/local/bin/{agent}"),
    ):
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return str(fallback)
    return None


def resolve_project_path(
    project: str | None,
    *,
    settings: Settings,
    memory: MemoryStore,
    safety_guard: SafetyGuard,
) -> tuple[str | None, str]:
    """Resolve a project path or short name (falling back to active_project) safely."""
    raw = (project or "").strip()
    if not raw:
        stored = memory.get_kv(_ACTIVE_PROJECT_KEY)
        if not stored:
            return (
                None,
                "No active project is set. Pass a project name/path or call set_active_project first.",
            )
        raw = stored.strip()

    expanded = os.path.expanduser(raw)
    if os.path.isabs(expanded) or "/" in raw or "\\" in raw:
        candidate = Path(expanded).resolve(strict=False)
    else:
        root = Path(settings.coding.projects_root).expanduser().resolve(strict=False)
        match: Path | None = None
        if root.is_dir():
            target_lower = raw.lower()
            exact_match: Path | None = None
            ci_match: Path | None = None
            for child in sorted(root.iterdir()):
                if not child.is_dir():
                    continue
                if child.name == raw:
                    exact_match = child.resolve(strict=False)
                    break
                if ci_match is None and child.name.lower() == target_lower:
                    ci_match = child.resolve(strict=False)
            match = exact_match or ci_match
        stored = memory.get_kv(_ACTIVE_PROJECT_KEY)
        if match is None and raw.lower() == "active" and stored:
            match = Path(stored).expanduser().resolve(strict=False)
        if match is None:
            return (None, f"Project '{raw}' was not found under {root}.")
        candidate = match

    allowed, reason = safety_guard.check_path_access(candidate)
    if not allowed:
        return (None, reason)

    if not candidate.is_dir():
        return (None, f"Project directory does not exist: {candidate}")

    return (str(candidate), "")


def _extract_text_from_obj(obj: dict[str, Any]) -> str | None:
    for key in ("result", "response", "text", "output", "content"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list):
            parts = [
                str(block.get("text", ""))
                for block in val
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ]
            joined = "".join(parts).strip()
            if joined:
                return joined

    message = obj.get("message")
    if isinstance(message, str) and message.strip():
        return message
    if isinstance(message, dict):
        return _extract_text_from_obj(message)
    return None


def _extract_session_id_from_obj(obj: dict[str, Any]) -> str | None:
    for key in ("session_id", "conversation_id", "conversationId", "sessionId", "chat_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def parse_cli_json_output(raw_stdout: str) -> tuple[str, str | None]:
    """Parse JSON, NDJSON, or plain-text stdout from agy/claude into (answer, session_id)."""
    text = raw_stdout.strip()
    if not text:
        return ("", None)

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        answer = _extract_text_from_obj(parsed)
        sid = _extract_session_id_from_obj(parsed)
        return (answer if answer is not None else text, sid)

    session_id: str | None = None
    last_answer: str | None = None
    delta_parts: list[str] = []
    parsed_any = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_any = True
        if session_id is None:
            session_id = _extract_session_id_from_obj(obj)
        if obj.get("type") == "result" or "result" in obj or "response" in obj:
            extracted = _extract_text_from_obj(obj)
            if extracted is not None:
                last_answer = extracted
        elif isinstance(obj.get("delta"), str):
            delta_parts.append(obj["delta"])
        else:
            extracted = _extract_text_from_obj(obj)
            if extracted is not None:
                last_answer = extracted

    if parsed_any:
        if last_answer is not None:
            return (last_answer, session_id)
        if delta_parts:
            return ("".join(delta_parts).strip(), session_id)
    return (text, session_id)


def build_cli_command(
    agent: Literal["agy", "claude"],
    binary: str,
    prompt: str,
    *,
    mode: Literal["plan", "edit"],
    resume_session_id: str | None = None,
) -> list[str]:
    """Construct the non-interactive subprocess argv for agy or claude."""
    if agent == "agy":
        argv = [binary, "--output-format", "json"]
        if mode == "plan":
            argv.extend(["--mode", "plan", "--sandbox"])
        else:
            argv.extend(["--mode", "accept-edits"])
        if resume_session_id and resume_session_id.strip():
            argv.extend(["--resume", resume_session_id.strip()])
        argv.extend(["--print", prompt])
        return argv

    argv = [binary, "--output-format", "json"]
    if mode == "plan":
        argv.extend(["--permission-mode", "plan"])
    else:
        argv.extend(["--permission-mode", "acceptEdits"])
    if resume_session_id and resume_session_id.strip():
        argv.extend(["--resume", resume_session_id.strip()])
    argv.extend(["-p", prompt])
    return argv


def _build_interactive_command(
    agent: Literal["agy", "claude"],
    binary: str,
    *,
    prompt: str | None = None,
    resume_session_id: str | None = None,
) -> list[str]:
    argv = [binary]
    if resume_session_id and resume_session_id.strip():
        argv.extend(["--resume", resume_session_id.strip()])
    if prompt and prompt.strip():
        if agent == "agy":
            argv.extend(["-i", prompt.strip()])
        else:
            argv.append(prompt.strip())
    return argv


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return

    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        return
    except asyncio.TimeoutError:
        pass

    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (asyncio.TimeoutError, ProcessLookupError):
        pass


async def _kill_process_group_fast(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM a job's process group, then SIGKILL whatever is left after a short grace."""
    # Jobs are spawned with start_new_session=True, so the group ID is the leader's PID.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=_EMERGENCY_GRACE_SECONDS)
    # Unconditional: children can outlive a leader that exited on SIGTERM.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


class CodingJobManager:
    """Runs, tracks, cancels, and hands off agy/claude coding jobs."""

    def __init__(
        self,
        settings: Settings,
        memory: MemoryStore,
        safety_guard: SafetyGuard,
        rex_client: RexClient,
        on_job_updated: JobUpdateCallback | None = None,
    ) -> None:
        self.settings = settings
        self.memory = memory
        self.safety_guard = safety_guard
        self.rex_client = rex_client
        self.on_job_updated = on_job_updated
        self._tasks: dict[str, asyncio.Task[CodingJobRecord]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled_ids: set[str] = set()
        self._background_ids: set[str] = set()

    async def start(self) -> None:
        """Mark any orphaned running jobs from a previous sidecar process as failed."""
        count = self.memory.mark_orphaned_coding_jobs_failed()
        if count:
            logger.info("Marked %d orphaned coding job(s) as failed on startup.", count)

    async def aclose(self) -> None:
        """Terminate any still-running coding job subprocesses on shutdown."""
        job_ids = list(self._tasks.keys())
        for job_id in job_ids:
            proc = self._procs.get(job_id)
            if proc is not None:
                await _terminate_process_group(proc)
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._procs.clear()
        self._cancelled_ids.clear()
        self._background_ids.clear()

    async def _emit_update(self, job: CodingJobRecord, *, announce: bool = False) -> None:
        if self.on_job_updated is None:
            return
        try:
            res = self.on_job_updated(job, announce)
            if inspect.isawaitable(res):
                await res
        except Exception:
            logger.exception("on_job_updated callback failed for %s", job.id)

    async def start_job(
        self,
        *,
        agent: str | None,
        mode: Literal["plan", "edit"],
        project_path: str,
        prompt: str,
        resume_session_id: str | None = None,
        wait_inline: bool | None = None,
    ) -> tuple[CodingJobRecord, bool]:
        """Spawn a coding CLI job, optionally waiting inline for plan mode."""
        agent_name = normalize_agent_name(agent, self.settings)
        binary = resolve_agent_binary(agent_name, self.settings)
        if not binary:
            raise FileNotFoundError(
                f"Coding agent CLI '{agent_name}' not found. "
                f"Install it or configure coding.{agent_name}_binary."
            )

        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("prompt must be a non-empty string.")

        allowed, reason = self.safety_guard.check_path_access(project_path)
        if not allowed:
            raise PermissionError(reason)

        resolved_dir = str(Path(project_path).expanduser().resolve(strict=False))
        if not Path(resolved_dir).is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {resolved_dir}")

        should_wait = (mode == "plan") if wait_inline is None else bool(wait_inline)
        argv = build_cli_command(
            agent_name,
            binary,
            clean_prompt,
            mode=mode,
            resume_session_id=resume_session_id,
        )
        env = build_tool_env(self.rex_client.binary_path())

        job = self.memory.create_coding_job(
            agent=agent_name,
            mode=mode,
            project_path=resolved_dir,
            prompt=self.safety_guard.redact_text(clean_prompt),
            status="running",
            cli_session_id=resume_session_id.strip() if resume_session_id else None,
        )
        await self._emit_update(job, announce=False)

        task = asyncio.create_task(self._run_job(job.id, argv, resolved_dir, env))
        self._tasks[job.id] = task

        if not should_wait:
            self._background_ids.add(job.id)
            return job, True

        inline_wait = max(0.0, float(self.settings.coding.inline_wait_seconds))
        try:
            finished = await asyncio.wait_for(asyncio.shield(task), timeout=inline_wait)
            return finished, False
        except asyncio.TimeoutError:
            self._background_ids.add(job.id)
            current = self.memory.get_coding_job(job.id) or job
            return current, True

    async def _run_job(
        self,
        job_id: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
    ) -> CodingJobRecord:
        timeout = max(1.0, float(self.settings.coding.job_timeout_seconds))
        proc: asyncio.subprocess.Process | None = None
        status = "failed"
        output = ""
        error = ""
        exit_code: int | None = None
        cli_session_id: str | None = None

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=_SUBPROCESS_STREAM_LIMIT,
            )
            self._procs[job_id] = proc
            if job_id in self._cancelled_ids:
                await _terminate_process_group(proc)
                status = "cancelled"
                error = "Cancelled by user."
            else:
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        proc.communicate(), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    await _terminate_process_group(proc)
                    status = "timed_out"
                    error = f"Job timed out after {timeout:.0f}s."
                    exit_code = proc.returncode
                else:
                    exit_code = proc.returncode
                    stdout_text = stdout_b.decode("utf-8", errors="replace")
                    stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
                    if job_id in self._cancelled_ids:
                        status = "cancelled"
                        error = "Cancelled by user."
                    else:
                        parsed_answer, parsed_sid = parse_cli_json_output(stdout_text)
                        cli_session_id = parsed_sid
                        output = self.safety_guard.redact_text(parsed_answer)
                        if exit_code == 0:
                            status = "completed"
                        else:
                            status = "failed"
                            raw_err = stderr_text or f"Process exited with code {exit_code}."
                            error = self.safety_guard.redact_text(raw_err)
        except asyncio.CancelledError:
            if proc is not None:
                await _terminate_process_group(proc)
            status = "cancelled"
            error = "Cancelled."
            raise
        except Exception as exc:
            status = "failed"
            error = self.safety_guard.redact_text(f"{type(exc).__name__}: {exc}")
        finally:
            self._procs.pop(job_id, None)
            self._tasks.pop(job_id, None)
            was_backgrounded = job_id in self._background_ids
            self._background_ids.discard(job_id)
            if job_id in self._cancelled_ids and status != "cancelled":
                status = "cancelled"
                error = error or "Cancelled by user."
            self._cancelled_ids.discard(job_id)

            update_fields: dict[str, Any] = {
                "status": status,
                "output": output,
                "error": error,
                "exit_code": exit_code,
                "finished_at": _utc_now_iso(),
            }
            if cli_session_id:
                update_fields["cli_session_id"] = cli_session_id
            updated = self.memory.update_coding_job(job_id, **update_fields)
            if updated is not None:
                await self._emit_update(updated, announce=was_backgrounded)

        result = self.memory.get_coding_job(job_id)
        assert result is not None
        return result

    async def cancel_job(self, job_id: str) -> CodingJobRecord | None:
        """Cancel a running coding job and terminate its process group."""
        existing = self.memory.get_coding_job(job_id)
        if existing is None:
            return None
        if existing.status in _TERMINAL_STATUSES:
            return existing

        self._cancelled_ids.add(job_id)
        proc = self._procs.get(job_id)
        if proc is not None:
            await _terminate_process_group(proc)

        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
            updated = self.memory.get_coding_job(job_id)
            if updated is not None:
                return updated

        updated = self.memory.update_coding_job(
            job_id,
            status="cancelled",
            error="Cancelled by user.",
            finished_at=_utc_now_iso(),
        )
        if updated is not None:
            await self._emit_update(updated, announce=False)
        return updated

    async def cancel_all(self) -> int:
        """Emergency-stop every running job quickly and without voice announcements."""
        running = {jid: task for jid, task in self._tasks.items() if not task.done()}
        if not running:
            return 0
        for job_id in running:
            self._cancelled_ids.add(job_id)
            self._background_ids.discard(job_id)
        procs = [self._procs[jid] for jid in running if jid in self._procs]
        await asyncio.gather(
            *(_kill_process_group_fast(proc) for proc in procs), return_exceptions=True
        )
        # Let _run_job persist the cancelled status; it finishes in the background if slower.
        await asyncio.wait(running.values(), timeout=_EMERGENCY_SETTLE_SECONDS)
        return len(running)

    async def open_in_rex(
        self,
        *,
        project_path: str | None = None,
        agent: str | None = None,
        prompt: str | None = None,
        resume_session_id: str | None = None,
        job_id: str | None = None,
        rex_session_id: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        """Open an interactive agy/claude session in Rex, optionally resuming a job."""
        linked_job: CodingJobRecord | None = None
        if job_id and job_id.strip():
            linked_job = self.memory.get_coding_job(job_id.strip())
            if linked_job is None:
                raise KeyError(f"Coding job '{job_id}' not found.")

        resolved_project = project_path or (linked_job.project_path if linked_job else None)
        if not resolved_project:
            raise ValueError("No project_path available for Rex handoff.")

        allowed, reason = self.safety_guard.check_path_access(resolved_project)
        if not allowed:
            raise PermissionError(reason)

        agent_name = normalize_agent_name(
            agent or (linked_job.agent if linked_job else None),
            self.settings,
        )
        binary = resolve_agent_binary(agent_name, self.settings)
        if not binary:
            raise FileNotFoundError(
                f"Coding agent CLI '{agent_name}' not found. "
                f"Install it or configure coding.{agent_name}_binary."
            )

        sid = (
            resume_session_id
            if resume_session_id is not None
            else (linked_job.cli_session_id if linked_job else None)
        )
        cmd = _build_interactive_command(
            agent_name,
            binary,
            prompt=prompt,
            resume_session_id=sid,
        )
        project_name = Path(resolved_project).name or "project"
        tab_label = (label or "").strip() or f"{agent_name}-{project_name}"
        opened = await self.rex_client.open_tab(
            cwd=resolved_project,
            label=tab_label,
            session_id=rex_session_id,
            command=cmd,
            focus_app=True,
        )

        if linked_job is not None:
            updated = self.memory.update_coding_job(
                linked_job.id,
                rex_session_id=opened.get("session_id"),
                rex_block_id=opened.get("block_id"),
            )
            if updated is not None:
                await self._emit_update(updated, announce=False)

        return {
            "agent": agent_name,
            "project_path": resolved_project,
            "cli_session_id": sid,
            "job_id": linked_job.id if linked_job else None,
            **opened,
        }


class CodingToolProvider:
    """Exposes active-project, coding-dispatcher, and Rex-handoff tools to Alfred."""

    def __init__(
        self,
        settings: Settings,
        memory: MemoryStore,
        safety_guard: SafetyGuard,
        job_manager: CodingJobManager,
    ) -> None:
        self.settings = settings
        self.memory = memory
        self.safety_guard = safety_guard
        self.job_manager = job_manager

    def get_tools(self) -> list[Tool]:
        return [
            Tool(
                name="set_active_project",
                description=(
                    "Set the active coding project directory in Alfred's persistent memory "
                    "(accepts a full path or short name under projects_root)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "project": {
                            "type": "string",
                            "description": "Project directory path or folder name in ~/Projects.",
                        }
                    },
                    "required": ["project"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._set_active_project,
                summary_builder=lambda args: f"Set active project to {args.get('project', '')}",
            ),
            Tool(
                name="get_active_project",
                description="Return the currently active coding project path.",
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.SAFE,
                handler=self._get_active_project,
                summary_builder=lambda _args: "Get active project",
            ),
            Tool(
                name="list_projects",
                description="List available project directories under the configured projects_root.",
                parameters={"type": "object", "properties": {}},
                safety_tier=SafetyTier.SAFE,
                handler=self._list_projects,
                summary_builder=lambda _args: "List coding projects",
            ),
            Tool(
                name="ask_coding_agent",
                description=(
                    "Ask agy or claude a question about a project's code. It cannot change files; "
                    "use run_coding_task for that. "
                    "Waits briefly inline and continues in the background if still running. "
                    "Requires user confirmation unless allowed for the project."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": "Question or analysis prompt for the coding agent.",
                        },
                        "agent": {
                            "type": "string",
                            "enum": ["agy", "claude"],
                            "description": "Which coding CLI to use (defaults to configured default_agent).",
                        },
                        "project": {
                            "type": "string",
                            "description": (
                                "Project name or path: the one the user names, otherwise the "
                                "active project."
                            ),
                        },
                        "resume_session_id": {
                            "type": "string",
                            "description": "Optional CLI session/conversation ID to resume.",
                        },
                    },
                    "required": ["prompt", "project"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._ask_coding_agent,
                data_labels=PRIVATE_AND_UNTRUSTED,
                pre_check=self._pre_check_project,
                approval_scope=lambda args: self._project_scope(args, "ask {agent} about code"),
                approval_note=_CLOUD_NOTE,
                summary_builder=lambda args: self._summary(args, "Ask {agent} about code"),
            ),
            Tool(
                name="run_coding_task",
                description=(
                    "Dispatch an editing coding task (mode='edit') to agy or claude in the "
                    "background. Requires user confirmation."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": "Implementation/editing instructions for the coding agent.",
                        },
                        "agent": {
                            "type": "string",
                            "enum": ["agy", "claude"],
                            "description": "Which coding CLI to use (defaults to configured default_agent).",
                        },
                        "project": {
                            "type": "string",
                            "description": (
                                "Project name or path: the one the user names, otherwise the "
                                "active project."
                            ),
                        },
                        "resume_session_id": {
                            "type": "string",
                            "description": "Optional CLI session/conversation ID to resume.",
                        },
                    },
                    "required": ["prompt", "project"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._run_coding_task,
                data_labels=PRIVATE_AND_UNTRUSTED,
                pre_check=self._pre_check_project,
                approval_note=_CLOUD_NOTE,
                approval_scope=lambda args: self._project_scope(args, "have {agent} edit code"),
                summary_builder=lambda args: self._summary(args, "Have {agent} edit code"),
            ),
            Tool(
                name="list_coding_jobs",
                description="List recent coding jobs dispatched to agy or claude.",
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of jobs to return (default 20).",
                        }
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._list_coding_jobs,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda _args: "List coding jobs",
            ),
            Tool(
                name="get_coding_job",
                description="Get the current status, output, error, and session IDs for a coding job.",
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Coding job ID returned by ask_coding_agent or run_coding_task.",
                        }
                    },
                    "required": ["job_id"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._get_coding_job,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda args: f"Get coding job {args.get('job_id', '')}",
            ),
            Tool(
                name="cancel_coding_job",
                description="Cancel a running coding job and terminate its subprocess group.",
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Coding job ID to cancel.",
                        }
                    },
                    "required": ["job_id"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._cancel_coding_job,
                summary_builder=lambda args: f"Cancel coding job {args.get('job_id', '')}",
            ),
            Tool(
                name="open_coding_session",
                description=(
                    "Open an interactive agy or claude session in a Rex tab, optionally resuming "
                    "a previous coding job or CLI session ID."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": "string",
                            "description": "Optional coding job ID to hand off into Rex.",
                        },
                        "agent": {
                            "type": "string",
                            "enum": ["agy", "claude"],
                            "description": "Agent CLI to launch interactively.",
                        },
                        "project": {
                            "type": "string",
                            "description": "Optional project name/path (defaults to job or active_project).",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "Optional initial interactive prompt.",
                        },
                        "resume_session_id": {
                            "type": "string",
                            "description": "Optional CLI session/conversation ID to resume.",
                        },
                        "rex_session_id": {
                            "type": "string",
                            "description": "Optional existing Rex session ID to open the tab inside.",
                        },
                    },
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._open_coding_session,
                summary_builder=lambda args: (
                    f"Open interactive coding session in Rex"
                    + (f" ({args.get('job_id')})" if args.get("job_id") else "")
                ),
            ),
        ]

    def _set_active_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project = args.get("project")
        if not isinstance(project, str) or not project.strip():
            return {"error": "project must be a non-empty string."}
        resolved, err = resolve_project_path(
            project,
            settings=self.settings,
            memory=self.memory,
            safety_guard=self.safety_guard,
        )
        if not resolved:
            return {"error": err}
        self.memory.set_kv(_ACTIVE_PROJECT_KEY, resolved)
        return {"active_project": resolved, "name": Path(resolved).name}

    def _get_active_project(self, _args: dict[str, Any]) -> dict[str, Any]:
        active = self.memory.get_kv(_ACTIVE_PROJECT_KEY)
        return {
            "active_project": active,
            "name": Path(active).name if active else None,
        }

    def _list_projects(self, _args: dict[str, Any]) -> dict[str, Any]:
        root = Path(self.settings.coding.projects_root).expanduser().resolve(strict=False)
        if not root.is_dir():
            return {"projects_root": str(root), "projects": []}
        projects: list[dict[str, str]] = []
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            allowed, _ = self.safety_guard.check_path_access(child)
            if not allowed:
                continue
            projects.append({"name": child.name, "path": str(child.resolve(strict=False))})
        return {
            "projects_root": str(root),
            "active_project": self.memory.get_kv(_ACTIVE_PROJECT_KEY),
            "projects": projects,
        }

    async def _ask_coding_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return {"error": "prompt must be a non-empty string."}
        resolved, err = resolve_project_path(
            str(args["project"]) if args.get("project") else None,
            settings=self.settings,
            memory=self.memory,
            safety_guard=self.safety_guard,
        )
        if not resolved:
            return {"error": err}
        try:
            job, went_bg = await self.job_manager.start_job(
                agent=str(args["agent"]) if args.get("agent") else None,
                mode="plan",
                project_path=resolved,
                prompt=prompt,
                resume_session_id=(
                    str(args["resume_session_id"]) if args.get("resume_session_id") else None
                ),
            )
        except (ValueError, FileNotFoundError, PermissionError, RexError) as exc:
            return {"error": str(exc)}
        payload = job.model_dump()
        payload["backgrounded"] = went_bg
        return payload

    def _resolve_project(self, args: dict[str, Any]) -> tuple[str | None, str]:
        return resolve_project_path(
            str(args["project"]) if args.get("project") else None,
            settings=self.settings,
            memory=self.memory,
            safety_guard=self.safety_guard,
        )

    def _summary(self, args: dict[str, Any], action: str) -> str:
        """Describe a request, naming the folder it will really use."""
        project, _err = self._resolve_project(args)
        agent = args.get("agent") or self.settings.coding.default_agent
        where = display_path(project) if project else args.get("project")
        return f"{action.format(agent=agent)} in {where}"

    def _pre_check_project(self, args: dict[str, Any]) -> str | None:
        """Report a missing project at once, rather than after the user approves."""
        project, reason = self._resolve_project(args)
        return None if project else reason

    def _project_scope(self, args: dict[str, Any], action: str) -> ApprovalScope | None:
        """Cover one kind of work by one agent in one project."""
        project, _err = self._resolve_project(args)
        if project is None:
            return None
        agent = normalize_agent_name(
            str(args["agent"]) if args.get("agent") else None, self.settings
        )
        return ApprovalScope(
            "project",
            json.dumps([agent, project]),
            f"{action.format(agent=agent)} in {display_path(project)}",
        )

    async def _run_coding_task(self, args: dict[str, Any]) -> dict[str, Any]:
        prompt = str(args.get("prompt", "")).strip()
        if not prompt:
            return {"error": "prompt must be a non-empty string."}
        resolved, err = resolve_project_path(
            str(args["project"]) if args.get("project") else None,
            settings=self.settings,
            memory=self.memory,
            safety_guard=self.safety_guard,
        )
        if not resolved:
            return {"error": err}
        try:
            job, went_bg = await self.job_manager.start_job(
                agent=str(args["agent"]) if args.get("agent") else None,
                mode="edit",
                project_path=resolved,
                prompt=prompt,
                resume_session_id=(
                    str(args["resume_session_id"]) if args.get("resume_session_id") else None
                ),
                wait_inline=False,
            )
        except (ValueError, FileNotFoundError, PermissionError, RexError) as exc:
            return {"error": str(exc)}
        payload = job.model_dump()
        payload["backgrounded"] = went_bg
        return payload

    def _list_coding_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_limit = args.get("limit", 20)
        limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 20
        jobs = self.memory.list_coding_jobs(limit=max(1, min(limit, 100)))
        return {
            "active_project": self.memory.get_kv(_ACTIVE_PROJECT_KEY),
            "jobs": [job.model_dump() for job in jobs],
        }

    def _get_coding_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return {"error": "job_id must be a non-empty string."}
        job = self.memory.get_coding_job(job_id)
        if job is None:
            return {"error": f"Coding job '{job_id}' not found."}
        return job.model_dump()

    async def _cancel_coding_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return {"error": "job_id must be a non-empty string."}
        job = await self.job_manager.cancel_job(job_id)
        if job is None:
            return {"error": f"Coding job '{job_id}' not found."}
        return job.model_dump()

    async def _open_coding_session(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args["job_id"]).strip() if args.get("job_id") else None
        project_path: str | None = None
        if args.get("project") or not job_id:
            resolved, err = resolve_project_path(
                str(args["project"]) if args.get("project") else None,
                settings=self.settings,
                memory=self.memory,
                safety_guard=self.safety_guard,
            )
            if not resolved and not job_id:
                return {"error": err}
            project_path = resolved
        try:
            return await self.job_manager.open_in_rex(
                project_path=project_path,
                agent=str(args["agent"]) if args.get("agent") else None,
                prompt=str(args["prompt"]) if args.get("prompt") else None,
                resume_session_id=(
                    str(args["resume_session_id"]) if args.get("resume_session_id") else None
                ),
                job_id=job_id,
                rex_session_id=str(args["rex_session_id"]) if args.get("rex_session_id") else None,
            )
        except (ValueError, KeyError, FileNotFoundError, PermissionError, RexError) as exc:
            return {"error": str(exc)}
