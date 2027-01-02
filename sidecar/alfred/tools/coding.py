"""Coding jobs for agy and claude: progress, separate copies, tests, review and Rex handoff."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from alfred.brain.memory import CodingJobRecord, MemoryStore
from alfred.config import Settings
from alfred.tools.approvals import PRIVATE_AND_UNTRUSTED, ApprovalScope, display_path
from alfred.tools.coding_agents import (
    STREAM_LIMIT,
    AcpAgent,
    AgentResult,
    drain,
    one_line,
    run_printing_agent,
    stop_process,
)
from alfred.tools.coding_requests import AgentAnswer, AgentRequest, Ask, ClaudeDesk
from alfred.tools.registry import Tool
from alfred.tools.rex import RexClient, RexError, build_tool_env
from alfred.tools.safety import SafetyGuard, SafetyTier
from alfred.tools.worktrees import (
    MAX_DIFF_CHARS,
    CopyError,
    Project,
    WorkCopy,
    changed_files,
    find_warnings,
    folder_size,
    look_at,
    make_copy,
    put_in_project,
    read_diff,
    remove_copy,
    snapshot,
)

logger = logging.getLogger(__name__)

# Together these must stay under the desktop shell's 2s /api/stop timeout.
_EMERGENCY_GRACE_SECONDS = 0.5
_EMERGENCY_SETTLE_SECONDS = 0.75
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out"})
# What the model writes when the user names no project.
_ACTIVE_NAMES = frozenset(
    {"active", "active project", "active_project", "current", "current project", "this project", "."}
)
_ACTIVE_PROJECT_KEY = "active_project"
_VALID_AGENTS = frozenset({"agy", "claude"})
_MAX_STEPS = 100
# Steps can come quickly, and each update sends the whole job to the app.
_STEP_UPDATE_SECONDS = 0.4
_MAX_TEST_CHARS = 20_000
# How long an agent waits for the user.
ANSWER_SECONDS = 1800.0
# Otherwise Claude Code stops waiting for an answer after 30 minutes, or carries on after two.
_CLAUDE_PATIENCE = {
    "CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS": "0",
    "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": str(int(ANSWER_SECONDS * 2_000)),
}
_NOBODY = "That was refused, because nobody is here to approve it."
_MAX_MODEL_DIFF_CHARS = 20_000
_CLOUD_NOTE = "Files from this project may be sent to the agent's cloud service."

JobUpdateCallback = Callable[[CodingJobRecord, bool], Awaitable[None] | None]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def project_settings(project_path: str | None, settings: Settings) -> dict[str, Any]:
    """Return what the user saved for a project: agent, setup, test and minutes."""
    return settings.coding.projects.get(project_path or "", {})


def normalize_agent_name(
    agent: str | None, settings: Settings, project_path: str | None = None
) -> Literal["agy", "claude"]:
    """Validate the requested agent, or use the one saved for the project or in general."""
    saved = project_settings(project_path, settings).get("agent")
    raw = (agent or saved or settings.coding.default_agent or "agy").strip().lower()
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
        if match is None and raw.lower() in _ACTIVE_NAMES and stored:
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


def _as_argument(prompt: str) -> str:
    """Keep a prompt that starts with a dash from being read as an option."""
    return f" {prompt}" if prompt.startswith("-") else prompt


def build_cli_command(
    agent: Literal["agy", "claude"],
    binary: str,
    prompt: str,
    *,
    mode: Literal["plan", "edit"],
    resume_session_id: str | None = None,
    test_command: str = "",
    asking: Sequence[str] = (),
) -> list[str]:
    """Construct the non-interactive subprocess argv for agy or claude."""
    if agent == "agy":
        if mode == "edit":
            return [binary, "acp"]  # The prompt is sent over the protocol.
        argv = [binary, "--output-format", "json", "--mode", "plan", "--sandbox"]
        if resume_session_id and resume_session_id.strip():
            argv.extend(["--resume", resume_session_id.strip()])
        argv.extend(["--print", _as_argument(prompt)])
        return argv

    argv = [binary, "--output-format", "stream-json", "--verbose"]
    argv.extend(["--permission-mode", "plan" if mode == "plan" else "acceptEdits"])
    # These characters have a meaning of their own in a rule.
    if mode == "edit" and test_command and not set(test_command) & set("(),*"):
        argv.extend(["--allowedTools", f"Bash({test_command})"])
    argv.extend(asking)
    if resume_session_id and resume_session_id.strip():
        argv.extend(["--resume", resume_session_id.strip()])
    argv.extend(["-p", _as_argument(prompt)])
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


class CodingJobManager:
    """Runs, tracks, cancels, and hands off agy/claude coding jobs."""

    def __init__(
        self,
        settings: Settings,
        memory: MemoryStore,
        safety_guard: SafetyGuard,
        rex_client: RexClient,
        on_job_updated: JobUpdateCallback | None = None,
        can_ask: bool = False,
    ) -> None:
        # Whether there is a screen where the user can answer an agent.
        self.can_ask = can_ask
        self.settings = settings
        self.memory = memory
        self.safety_guard = safety_guard
        self.rex_client = rex_client
        self.on_job_updated = on_job_updated
        self.copies_root = settings.resolved_data_dir.resolve() / "worktrees"
        self._tasks: dict[str, asyncio.Task[CodingJobRecord]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._talks: dict[str, AcpAgent] = {}
        self._requests: dict[str, tuple[str, asyncio.Future[AgentAnswer]]] = {}
        self._limits: dict[str, asyncio.Timeout] = {}
        # Whether the last answer covers the same request for the rest of the round.
        self._remember: dict[str, bool] = {}
        self._cancelled_ids: set[str] = set()
        self._background_ids: set[str] = set()
        # Jobs whose copy is being used or deleted.
        self._choosing: set[str] = set()
        self._updates: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Mark any orphaned running jobs from a previous sidecar process as failed."""
        count = self.memory.mark_orphaned_coding_jobs_failed()
        if count:
            logger.info("Marked %d orphaned coding job(s) as failed on startup.", count)

    async def aclose(self) -> None:
        """Terminate any still-running coding job subprocesses on shutdown."""
        tasks = list(self._tasks.values())
        await asyncio.gather(
            *(stop_process(proc) for proc in list(self._procs.values())), return_exceptions=True
        )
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
        agent_name = normalize_agent_name(agent, self.settings, str(Path(project_path).resolve()))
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
        job = self.memory.create_coding_job(
            agent=agent_name,
            mode=mode,
            project_path=resolved_dir,
            prompt=self.safety_guard.redact_text(clean_prompt),
            status="running",
            cli_session_id=resume_session_id.strip() if resume_session_id else None,
        )
        await self._emit_update(job, announce=False)
        task = self._begin(job.id, lambda: self._work(job.id, binary, clean_prompt))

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

    def _begin(
        self, job_id: str, work: Callable[[], Awaitable[dict[str, Any]]]
    ) -> asyncio.Task[CodingJobRecord]:
        task = asyncio.create_task(self._run_job(job_id, work))
        self._tasks[job_id] = task
        return task

    async def _run_job(
        self, job_id: str, work: Callable[[], Awaitable[dict[str, Any]]]
    ) -> CodingJobRecord:
        """Do one round of work on a job, and record how it ended."""
        fields: dict[str, Any] = {"status": "failed"}
        try:
            fields = await work()
        except asyncio.CancelledError:
            fields = {"status": "cancelled", "error": "Cancelled."}
            raise
        except TimeoutError:
            fields = {"status": "timed_out", "error": "The job reached its time limit."}
        except CopyError as exc:
            fields = {"status": "failed", "error": self.safety_guard.redact_text(str(exc))}
        except Exception as exc:
            logger.exception("Coding job %s failed", job_id)
            fields = {
                "status": "failed",
                "error": self.safety_guard.redact_text(f"{type(exc).__name__}: {exc}"),
            }
        finally:
            self._tasks.pop(job_id, None)
            announce = job_id in self._background_ids
            self._background_ids.discard(job_id)
            if job_id in self._cancelled_ids:
                fields = {**fields, "status": "cancelled", "error": "Cancelled by user."}
            self._cancelled_ids.discard(job_id)
            updated = self.memory.update_coding_job(job_id, **fields, finished_at=_utc_now_iso())
            if updated is not None:
                await self._emit_update(updated, announce=announce)

        result = self.memory.get_coding_job(job_id)
        assert result is not None
        return result

    def _time_limit(self, job: CodingJobRecord) -> float:
        minutes = project_settings(job.project_path, self.settings).get("minutes")
        return max(1.0, float(minutes * 60 if minutes else self.settings.coding.job_timeout_seconds))

    def _step_recorder(self, job_id: str) -> Callable[[str], None]:
        """Return a function that saves a step, and tells the app at most a few times a second."""
        job = self.memory.get_coding_job(job_id)
        steps = list(job.steps) if job is not None else []
        last = 0.0
        waiting = False

        async def tell() -> None:
            nonlocal last, waiting
            await asyncio.sleep(max(0.0, last + _STEP_UPDATE_SECONDS - time.monotonic()))
            last, waiting = time.monotonic(), False
            # As it is now, so that the newest step is never held back.
            current = self.memory.get_coding_job(job_id)
            if current is not None and current.status == "running":
                await self._emit_update(current)

        def record(step: str) -> None:
            nonlocal waiting
            steps.append(self.safety_guard.redact_text(step))
            del steps[:-_MAX_STEPS]
            self.memory.update_coding_job(job_id, steps=steps)
            if not waiting:
                waiting = True
                task = asyncio.create_task(tell())
                self._updates.add(task)
                task.add_done_callback(self._updates.discard)

        return record

    async def _spawn(self, job_id: str, argv: list[str], cwd: str, *, talk: bool = False) -> asyncio.subprocess.Process:
        env = build_tool_env(self.rex_client.binary_path())
        # Otherwise running Python leaves files that look like the agent's work.
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.update(_CLAUDE_PATIENCE)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE if talk else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=STREAM_LIMIT,
        )
        self._procs[job_id] = proc
        if job_id in self._cancelled_ids:
            await stop_process(proc)
        return proc

    async def _run_agent(
        self, job: CodingJobRecord, binary: str, prompt: str, cwd: str, on_step: Callable[[str], None]
    ) -> AgentResult:
        test = project_settings(job.project_path, self.settings).get("test", "")
        ask = self._asker(job, cwd, test, on_step)
        if job.agent == "claude" and job.mode == "edit" and self.can_ask:
            async with ClaudeDesk(ask, cwd) as desk:
                return await self._run_agent_process(job, binary, prompt, cwd, on_step, test, ask, desk.options())
        return await self._run_agent_process(job, binary, prompt, cwd, on_step, test, ask)

    async def _run_agent_process(
        self, job: CodingJobRecord, binary: str, prompt: str, cwd: str,
        on_step: Callable[[str], None], test: str, ask: Ask, asking: Sequence[str] = (),
    ) -> AgentResult:
        mode: Literal["plan", "edit"] = "plan" if job.mode == "plan" else "edit"
        talks = job.agent == "agy" and mode == "edit"
        argv = build_cli_command(
            "agy" if job.agent == "agy" else "claude", binary, prompt, mode=mode,
            resume_session_id=job.cli_session_id, test_command=test, asking=asking,
        )
        proc = await self._spawn(job.id, argv, cwd, talk=talks)
        try:
            async with asyncio.timeout(self._time_limit(job)) as limit:
                self._limits[job.id] = limit
                if not talks:
                    return await run_printing_agent(
                        proc, cwd=cwd, on_step=on_step, parse=parse_cli_json_output
                    )
                agent = AcpAgent(proc, cwd, on_step, ask, session_id=job.cli_session_id)
                self._talks[job.id] = agent
                return await agent.run(prompt)
        except TimeoutError:
            if (agent := self._talks.get(job.id)) is not None:
                await agent.cancel()
            raise
        finally:
            self._talks.pop(job.id, None)
            self._limits.pop(job.id, None)
            await stop_process(proc)
            self._procs.pop(job.id, None)

    def _asker(self, job: CodingJobRecord, cwd: str, test: str, on_step: Callable[[str], None]) -> Ask:
        """Return how an agent asks the user something during one round of work."""
        allowed: set[tuple[str, str, str]] = set()
        one_at_a_time = asyncio.Lock()
        project = os.path.realpath(cwd)

        async def ask(request: AgentRequest) -> AgentAnswer:
            what = request.command if request.command is not None else request.title
            if request.command is not None:
                fine, reason = self.safety_guard.check_shell_command(request.command, request.folder)
                if not fine:
                    on_step(one_line(f"Blocked: {what}"))
                    return AgentAnswer(reason=f"Alfred blocks that command: {reason}")
                inside = Path(os.path.realpath(request.folder)).is_relative_to(project)
                if test and request.detail.strip() == test and inside:
                    return AgentAnswer(allowed=True)
            if request.kind == "question" and not request.questions:
                return AgentAnswer(reason="That can't be shown to the user.")
            same = (request.title, request.detail, request.folder)
            if not self.can_ask:
                if request.kind == "permission":
                    on_step(one_line(f"Not allowed: {what}"))
                return AgentAnswer(reason=_NOBODY)
            async with one_at_a_time:
                if request.kind == "permission" and same in allowed:
                    return AgentAnswer(allowed=True)
                answer, remember = await self._wait_for_user(job.id, request)
            if request.kind == "permission":
                if answer.allowed and remember:
                    allowed.add(same)
                on_step(one_line(f"{'You allowed' if answer.allowed else 'Not allowed'}: {what}"))
            else:
                on_step("You answered its question" if answer.allowed else "Its question was not answered")
            return answer

        return ask

    async def _wait_for_user(self, job_id: str, request: AgentRequest) -> tuple[AgentAnswer, bool]:
        """Show a request with the job until the user answers, without using up the job's time."""
        limit = self._limits.get(job_id)
        ends = limit.when() if limit is not None else None
        loop = asyncio.get_running_loop()
        started = loop.time()
        if limit is not None and ends is not None:
            limit.reschedule(None)
        answer: asyncio.Future[AgentAnswer] = loop.create_future()
        self._requests[job_id] = (request.id, answer)
        self._remember[job_id] = False
        try:
            request.expires_at = time.time() + ANSWER_SECONDS
            waiting = self.memory.update_coding_job(job_id, request=request.model_dump())
            if waiting is not None:
                await self._emit_update(waiting, announce=True)
            try:
                async with asyncio.timeout(ANSWER_SECONDS):
                    return await answer, self._remember[job_id]
            except TimeoutError:
                return AgentAnswer(reason="The user did not answer in time."), False
        finally:
            self._requests.pop(job_id, None)
            self._remember.pop(job_id, None)
            if limit is not None and ends is not None and not limit.expired():
                with suppress(RuntimeError):  # The agent may have stopped meanwhile.
                    limit.reschedule(ends + loop.time() - started)
            current = self.memory.update_coding_job(job_id, request=None)
            if current is not None:
                await self._emit_update(current)

    def answer(
        self, job_id: str, request_id: str, *, allow: bool, for_job: bool = False,
        answers: dict[str, list[str]] | None = None,
    ) -> None:
        """Pass on the user's answer. Only the user may call this, by a click."""
        waiting = self._requests.get(job_id)
        if waiting is None or waiting[0] != request_id or waiting[1].done():
            raise CopyError("The agent is no longer waiting for this.")
        job = self.memory.get_coding_job(job_id)
        given = {key: [v.strip() for v in values if v.strip()] for key, values in (answers or {}).items()}
        given = {key: values for key, values in given.items() if values}
        reason = "The user said no."
        if job is not None and job.request is not None and job.request["kind"] == "question":
            known = {question["key"] for question in job.request["questions"]}
            if allow and (not given or not given.keys() <= known):
                raise ValueError("Answer the question first.")
            reason = "The user chose not to answer. Use your own judgment, and say what you assumed."
        self._remember[job_id] = for_job
        waiting[1].set_result(AgentAnswer(allowed=allow, answers=given, reason=reason))

    async def _run_command(self, job: CodingJobRecord, command: str, cwd: str) -> dict[str, Any]:
        """Run a command the user saved for a project."""
        allowed, reason = self.safety_guard.check_shell_command(command, cwd)
        if not allowed:
            return {"command": command, "passed": False, "output": reason}
        proc = await self._spawn(job.id, ["/bin/zsh", "-c", f"exec 2>&1; {command}"], cwd)
        assert proc.stdout is not None
        output = asyncio.create_task(drain(proc.stdout, _MAX_TEST_CHARS))
        note = ""
        try:
            async with asyncio.timeout(self._time_limit(job)):
                code = await proc.wait()
        except TimeoutError:
            code, note = None, "\nIt was stopped at the time limit."
        finally:
            await stop_process(proc)
            self._procs.pop(job.id, None)
        try:
            async with asyncio.timeout(2.0):
                text = await output
        except TimeoutError:
            text = ""
        return {
            "command": command, "passed": code == 0,
            "output": self.safety_guard.redact_text((text + note).strip()),
        }

    async def _work(self, job_id: str, binary: str, prompt: str) -> dict[str, Any]:
        """Prepare a copy if needed, let the agent work, then look at what it did."""
        job = self.memory.get_coding_job(job_id)
        assert job is not None
        step = self._step_recorder(job_id)
        copy = WorkCopy.model_validate(job.work_copy) if job.work_copy else None
        saved = project_settings(job.project_path, self.settings)
        project = await asyncio.to_thread(self.look_at, job.project_path) if job.mode == "edit" else None
        if copy is None and project is not None:
            step("Making a separate copy of the project")
            copy = await make_copy(project, job.id, self.copies_root)
            self.memory.update_coding_job(job_id, work_copy=copy.model_dump())
            if (setup := saved.get("setup")) and job_id not in self._cancelled_ids:
                step(f"Setting up: {setup}")
                ready = await self._run_command(job, setup, copy.work_folder)
                if not ready["passed"]:
                    return {"status": "failed", "error": f"The setup command failed.\n{ready['output']}"}
        if job_id in self._cancelled_ids:
            return {"status": "cancelled"}

        cwd = copy.work_folder if copy is not None else job.project_path
        try:
            ended = await self._run_agent(job, binary, prompt, cwd, step)
        except TimeoutError:
            # What it managed to do can still be looked at.
            return {
                "status": "timed_out",
                "error": f"The job reached its time limit of {self._time_limit(job) / 60:g} minutes.",
                "snapshot": await snapshot(copy) if copy is not None else "",
            }
        fields: dict[str, Any] = {
            "status": ended.status,
            "output": self.safety_guard.redact_text(ended.answer),
            "error": self.safety_guard.redact_text(ended.error),
        }
        if ended.session_id:
            fields["cli_session_id"] = ended.session_id
            self.memory.update_coding_job(job_id, cli_session_id=ended.session_id)
        if copy is not None:
            fields |= await self._look_over(
                job, copy, step, test=ended.status == "completed" and job_id not in self._cancelled_ids
            )
        return fields

    async def _look_over(
        self, job: CodingJobRecord, copy: WorkCopy, step: Callable[[str], None], *, test: bool
    ) -> dict[str, Any]:
        """Record the files as they are, then run the project's tests on them."""
        tree = await snapshot(copy)
        command = project_settings(job.project_path, self.settings).get("test")
        tests = None
        if test and command:
            step(f"Running your tests: {command}")
            tests = await self._run_command(job, command, copy.work_folder)
        return {"snapshot": tree, "tests": tests}

    def look_at(self, project_path: str) -> Project | None:
        """Return the git project to copy, or None if the folder will be edited directly."""
        project = look_at(project_path)
        if project is None or not self.safety_guard.check_path_access(project.repo)[0]:
            return None
        return project

    def _finished_with_copy(self, job_id: str) -> tuple[CodingJobRecord, WorkCopy]:
        job = self.memory.get_coding_job(job_id)
        if job is None:
            raise KeyError(f"Coding job '{job_id}' not found.")
        if job_id in self._tasks or job_id in self._choosing or job.status not in _TERMINAL_STATUSES:
            raise CopyError("The job is still running.")
        if job.work_copy is None:
            raise CopyError(
                f"The changes were already {job.outcome}." if job.outcome
                else "This job has no separate copy. It worked in the project folder itself."
            )
        return job, WorkCopy.model_validate(job.work_copy)

    async def send_back(self, job_id: str, prompt: str) -> CodingJobRecord:
        """Continue a finished job in the same copy and conversation."""
        job, _copy = self._finished_with_copy(job_id)
        comment = prompt.strip()
        if not comment:
            raise ValueError("Say what to change.")
        binary = resolve_agent_binary(job.agent, self.settings)
        if not binary:
            raise FileNotFoundError(f"Coding agent CLI '{job.agent}' not found.")
        updated = self._restart(
            job, prompt=f"{job.prompt}\n\nSent back: {self.safety_guard.redact_text(comment)}"
        )
        self._background_ids.add(job_id)
        self._begin(job_id, lambda: self._work(job_id, binary, comment))
        await self._emit_update(updated)
        return updated

    async def check_again(self, job_id: str) -> CodingJobRecord:
        """Look at the copy as it is now, and run the tests again."""
        job, copy = self._finished_with_copy(job_id)
        before = {"status": job.status, "error": job.error}
        updated = self._restart(job)

        async def check() -> dict[str, Any]:
            return before | await self._look_over(job, copy, self._step_recorder(job_id), test=True)

        self._begin(job_id, check)
        await self._emit_update(updated)
        return updated

    def _restart(self, job: CodingJobRecord, **fields: Any) -> CodingJobRecord:
        updated = self.memory.update_coding_job(
            job.id, status="running", error="", snapshot="", tests=None,
            started_at=_utc_now_iso(), finished_at=None, **fields,
        )
        assert updated is not None
        return updated

    async def review(self, job_id: str, *, path: str | None = None) -> dict[str, Any]:
        """Return what a finished job changed, as read from git."""
        job, copy = self._finished_with_copy(job_id)
        tree = job.snapshot
        if not tree:
            tree = await snapshot(copy)
            self.memory.update_coding_job(job_id, snapshot=tree)
        files = await changed_files(copy, tree)
        diff = await read_diff(copy, tree)
        warnings = find_warnings(files, diff, lambda text: self.safety_guard.redact_text(text) != text)
        if path is not None:
            diff = await read_diff(copy, tree, path)
        return {
            "snapshot": tree,
            "files": [item.model_dump() for item in files],
            "diff": diff[:MAX_DIFF_CHARS],
            "diff_cut": len(diff) > MAX_DIFF_CHARS,
            "warnings": warnings,
            "tests": job.tests,
            "test_command": project_settings(job.project_path, self.settings).get("test", ""),
        }

    async def size_of_copy(self, job_id: str) -> int:
        """Return how much space a job's copy uses."""
        _job, copy = self._finished_with_copy(job_id)
        return await asyncio.to_thread(folder_size, copy.folder)

    async def choose(self, job_id: str, *, use: str | None) -> CodingJobRecord:
        """Put the reviewed changes in the project, or drop them. Either way, delete the copy.

        `use` names the snapshot the user looked at. Only the user may call this, by a click.
        """
        job, copy = self._finished_with_copy(job_id)
        if use is not None and use != job.snapshot:
            raise CopyError("The changes are not the ones you looked at. Review them again.")
        self._choosing.add(job_id)
        try:
            if use is not None:
                await put_in_project(copy, use)
                # Recorded first, so that they can't be used twice if deleting the copy fails.
                self.memory.update_coding_job(job_id, outcome="used", work_copy=None)
            try:
                await remove_copy(copy, self.copies_root)
            except (CopyError, OSError):
                if use is None:
                    raise
                logger.exception("Could not delete the copy in %s", copy.folder)
            updated = self.memory.update_coding_job(
                job_id, outcome="used" if use is not None else "discarded", work_copy=None
            )
        finally:
            self._choosing.discard(job_id)
        assert updated is not None
        await self._emit_update(updated)
        return updated

    async def cancel_job(self, job_id: str) -> CodingJobRecord | None:
        """Cancel a running coding job and terminate its process group."""
        existing = self.memory.get_coding_job(job_id)
        if existing is None:
            return None
        if existing.status in _TERMINAL_STATUSES:
            return existing

        self._cancelled_ids.add(job_id)
        if (agent := self._talks.get(job_id)) is not None:
            stopping = asyncio.create_task(agent.cancel())
            await asyncio.sleep(0)  # First it has to know that what follows is not a refusal.
            self._drop_request(job_id)
            await stopping
        self._drop_request(job_id)
        proc = self._procs.get(job_id)
        if proc is not None:
            await stop_process(proc)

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

    def _drop_request(self, job_id: str) -> None:
        if (waiting := self._requests.get(job_id)) is not None and not waiting[1].done():
            waiting[1].set_result(AgentAnswer(reason="The job was cancelled."))

    async def cancel_all(self) -> int:
        """Emergency-stop every running job quickly and without voice announcements."""
        running = {jid: task for jid, task in self._tasks.items() if not task.done()}
        if not running:
            return 0
        for job_id in running:
            self._cancelled_ids.add(job_id)
            self._background_ids.discard(job_id)
            self._drop_request(job_id)
        procs = [self._procs[jid] for jid in running if jid in self._procs]
        await asyncio.gather(
            *(stop_process(proc, _EMERGENCY_GRACE_SECONDS) for proc in procs), return_exceptions=True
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
        folder = resolved_project
        if linked_job is not None and linked_job.work_copy is not None:
            folder = WorkCopy.model_validate(linked_job.work_copy).work_folder
        elif linked_job is not None and linked_job.outcome and resume_session_id is None:
            sid = None  # The agent keeps conversations by folder, and that one is gone.
        cmd = _build_interactive_command(
            agent_name,
            binary,
            prompt=prompt,
            resume_session_id=sid,
        )
        project_name = Path(resolved_project).name or "project"
        tab_label = (label or "").strip() or f"{agent_name}-{project_name}"
        opened = await self.rex_client.open_tab(
            cwd=folder,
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
                            "description": (
                                "The one the user names, such as claude. If they name none, leave "
                                "this out to use their usual one."
                            ),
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
                    "Have agy or claude change a project's code, in the background. It works in a "
                    "separate copy of a git project. Nothing is in the project until the user "
                    "reviews it in the Jobs window and uses the changes. Requires user confirmation."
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
                            "description": (
                                "The one the user names, such as claude. If they name none, leave "
                                "this out to use their usual one."
                            ),
                        },
                        "project": {
                            "type": "string",
                            "description": (
                                "Project name or path: the one the user names, otherwise the "
                                "active project."
                            ),
                        },
                    },
                    "required": ["prompt", "project"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._run_coding_task,
                data_labels=PRIVATE_AND_UNTRUSTED,
                pre_check=self._pre_check_project,
                approval_note=self._edit_note,
                approval_scope=lambda args: self._project_scope(args, "have {agent} edit code"),
                summary_builder=lambda args: self._summary(args, "Have {agent} edit code"),
            ),
            Tool(
                name="send_back_coding_job",
                description=(
                    "Have the same agent continue a finished editing job in its separate copy, for "
                    "example to fix problems found in review."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                        "prompt": {"type": "string", "description": "What to change or finish."},
                    },
                    "required": ["job_id", "prompt"],
                },
                safety_tier=SafetyTier.CONFIRM,
                handler=self._send_back,
                data_labels=PRIVATE_AND_UNTRUSTED,
                pre_check=self._pre_check_send_back,
                approval_note=_CLOUD_NOTE,
                approval_scope=lambda args: self._project_scope(
                    self._job_args(args), "have {agent} edit code"
                ),
                summary_builder=lambda args: self._summary(
                    self._job_args(args), "Send the job back to {agent}"
                ),
            ),
            Tool(
                name="get_coding_changes",
                description=(
                    "Read what a finished editing job really changed: files, diff, warnings, and "
                    "the result of the tests Alfred ran. The agent's own account is only a claim."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                        "file": {"type": "string", "description": "Only the diff of this file."},
                    },
                    "required": ["job_id"],
                },
                safety_tier=SafetyTier.SAFE,
                handler=self._get_changes,
                data_labels=PRIVATE_AND_UNTRUSTED,
                summary_builder=lambda args: f"Read the changes of coding job {args.get('job_id', '')}",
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
        payload = self._for_model(job)
        payload["backgrounded"] = went_bg
        return payload

    def _job_args(self, args: dict[str, Any]) -> dict[str, Any]:
        """Describe a job's agent and project the way starting one does."""
        job = self.memory.get_coding_job(str(args.get("job_id") or ""))
        return {"agent": job.agent, "project": job.project_path} if job is not None else {"project": "?/"}

    def _pre_check_send_back(self, args: dict[str, Any]) -> str | None:
        try:
            self.job_manager._finished_with_copy(str(args.get("job_id") or ""))
        except (KeyError, CopyError) as exc:
            return str(exc.args[0])
        return None

    async def _send_back(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            job = await self.job_manager.send_back(str(args["job_id"]), str(args["prompt"]))
        except (KeyError, ValueError, CopyError, FileNotFoundError) as exc:
            return {"error": str(exc.args[0])}
        return self._for_model(job)

    async def _get_changes(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            found = await self.job_manager.review(str(args["job_id"]), path=args.get("file") or None)
        except (KeyError, CopyError) as exc:
            return {"error": str(exc.args[0])}
        diff = self.safety_guard.redact_text(found["diff"])
        result = {
            "files": found["files"], "warnings": found["warnings"],
            "tests_run_by_alfred": found["tests"]
            or "Not run. The user can save a test command in Settings, under Coding.",
            "diff": diff[:_MAX_MODEL_DIFF_CHARS],
            "in_the_project": "No. The user must review and use the changes in the Jobs window.",
        }
        if len(diff) > _MAX_MODEL_DIFF_CHARS:
            result["note"] = "The diff is long, so only the start is shown. Use `file` for one file."
        return result

    def _for_model(self, job: CodingJobRecord) -> dict[str, Any]:
        """Describe a job without what only the app needs."""
        found = job.model_dump(exclude={"steps", "work_copy", "snapshot", "request"})
        found["latest_step"] = job.steps[-1] if job.steps else ""
        if job.request is not None:
            asked = [question["text"] for question in job.request["questions"]]
            found["waiting_for_the_user"] = {
                "what": self.safety_guard.redact_text(
                    "\n".join(asked) or f"{job.request['title']} {job.request['detail']}"
                )[:2_000],
                "how": "Only the user can answer, in the Jobs window. Tell them, and don't answer for them.",
            }
        if job.mode == "edit":
            found["changes"] = (
                "In the project, uncommitted. The user chose to use them." if job.outcome == "used"
                else "Discarded by the user." if job.outcome == "discarded"
                else "In a separate copy. The user must review and use them in the Jobs window."
                if job.work_copy is not None
                else "Made directly in the project folder." if job.steps or job.output else "None yet."
            )
        return found

    def _edit_note(self, args: dict[str, Any]) -> str:
        """Say where the agent will work, and what it won't see."""
        path, _err = self._resolve_project(args)
        project = self.job_manager.look_at(path) if path else None
        if project is None:
            where = "This folder has no git history to copy, so its files are changed directly."
        else:
            where = "The agent works in a separate copy, from your last commit."
            if project.uncommitted:
                files = "1 file" if project.uncommitted == 1 else f"{project.uncommitted} files"
                where += f" It won't see your uncommitted changes to {files}."
        return f"{where} {_CLOUD_NOTE}"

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
        agent = normalize_agent_name(args.get("agent"), self.settings, project)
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
            str(args["agent"]) if args.get("agent") else None, self.settings, project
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
                wait_inline=False,
            )
        except (ValueError, FileNotFoundError, PermissionError, RexError) as exc:
            return {"error": str(exc)}
        payload = self._for_model(job)
        payload["backgrounded"] = went_bg
        return payload

    def _list_coding_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_limit = args.get("limit", 20)
        limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 20
        jobs = self.memory.list_coding_jobs(limit=max(1, min(limit, 100)))
        return {
            "active_project": self.memory.get_kv(_ACTIVE_PROJECT_KEY),
            "jobs": [self._for_model(job) for job in jobs],
        }

    def _get_coding_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return {"error": "job_id must be a non-empty string."}
        job = self.memory.get_coding_job(job_id)
        if job is None:
            return {"error": f"Coding job '{job_id}' not found."}
        return self._for_model(job)

    async def _cancel_coding_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id", "")).strip()
        if not job_id:
            return {"error": "job_id must be a non-empty string."}
        job = await self.job_manager.cancel_job(job_id)
        if job is None:
            return {"error": f"Coding job '{job_id}' not found."}
        return self._for_model(job)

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
