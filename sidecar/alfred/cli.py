"""Standalone CLI runner for Alfred (Brain, Memory, Voice & macOS Hands)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import select
import sys
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from alfred.brain.agent import VALID_EFFORT_MODES, Agent
from alfred.brain.client import LLMClient, ToolCallRequest
from alfred.brain.memory import MemoryStore
from alfred.config import Settings, load_settings
from alfred.paths import add_usual_tool_folders
from alfred.tools.accessibility import Apps
from alfred.tools.apple_calendar import AppleCalendarProvider
from alfred.tools.apple_mail import AppleMailProvider
from alfred.tools.approvals import ApprovalStore
from alfred.tools.coding import CodingJobManager, CodingToolProvider
from alfred.tools.documents import DocumentToolProvider
from alfred.tools.eyes import EyesToolProvider, WindowVisibilityHook
from alfred.tools.files import FilesToolProvider
from alfred.tools.history import HistoryToolProvider
from alfred.tools.input import InputToolProvider, is_accessibility_trusted
from alfred.tools.mac_apps import MacApps, MacAppToolProvider
from alfred.tools.mcp import MCPManager
from alfred.tools.memory_tools import MemoryToolProvider
from alfred.tools.registry import ToolRegistry
from alfred.tools.rex import RexClient, RexToolProvider
from alfred.tools.safety import (
    AuditLogger,
    ConfirmRequest,
    ConfirmationManager,
    SafetyGuard,
    confirmation_speech,
)
from alfred.tools.search import SearchToolProvider
from alfred.tools.services import Services
from alfred.tools.skills import SkillStore, SkillToolProvider
from alfred.tools.system import SystemToolProvider, check_macos_permissions
from alfred.tools.web import WebToolProvider
from alfred.tools.websites import Websites, WebsiteToolProvider

logger = logging.getLogger(__name__)

_KEYCODE_Q = 12


def build_tool_registry(
    settings: Settings,
    memory: MemoryStore,
    *,
    client: LLMClient | None = None,
    confirm_mgr: ConfirmationManager | None = None,
    visibility_hook: WindowVisibilityHook | None = None,
    rex_client: RexClient | None = None,
    coding_manager: CodingJobManager | None = None,
) -> tuple[ToolRegistry, ConfirmationManager]:
    """Construct ToolRegistry with built-in providers and discovered plugins."""
    guard = SafetyGuard(settings)
    audit = AuditLogger(settings.actions_log_path, memory, guard)
    mgr = confirm_mgr or ConfirmationManager(
        timeout_seconds=float(settings.safety.confirm_timeout_seconds)
    )
    vision_client = client or LLMClient(settings)
    resolved_rex = rex_client or RexClient(settings, guard)
    resolved_coding = coding_manager or CodingJobManager(
        settings, memory, guard, resolved_rex
    )
    registry = ToolRegistry(guard, mgr, audit, ApprovalStore(settings.db_path))
    registry.services = Services(settings, memory)
    registry.websites = Websites()
    registry.register_provider(SystemToolProvider(window_mode_hook=visibility_hook))
    apps = Apps()
    registry.register_provider(InputToolProvider(guard, apps))
    registry.register_provider(
        EyesToolProvider(
            client=vision_client,
            confirm_mgr=mgr,
            safety_guard=guard,
            visibility_hook=visibility_hook,
            apps=apps,
        )
    )
    registry.register_provider(FilesToolProvider(settings, guard))
    registry.register_provider(WebToolProvider(settings))
    registry.register_provider(SearchToolProvider(settings))
    registry.register_provider(WebsiteToolProvider(registry.websites, guard))
    registry.mac_apps = MacApps(apps)
    registry.register_provider(MacAppToolProvider(registry.mac_apps, guard))
    registry.register_provider(DocumentToolProvider(settings, guard))
    registry.register_provider(AppleMailProvider(registry.services))
    registry.register_provider(AppleCalendarProvider(registry.services))
    registry.register_provider(MemoryToolProvider(memory))
    registry.register_provider(HistoryToolProvider(settings, memory, guard))
    registry.register_provider(SkillToolProvider(SkillStore(settings, memory)))
    registry.register_provider(RexToolProvider(resolved_rex, guard))
    registry.register_provider(CodingToolProvider(settings, memory, guard, resolved_coding))

    bundled_plugins_dir = Path(__file__).resolve().parent / "tools" / "plugins"
    user_plugins_dir = settings.resolved_data_dir / "plugins"
    registry.discover_plugins(bundled_plugins_dir)
    registry.discover_plugins(user_plugins_dir)
    return registry, mgr


def _print_help() -> None:
    print("Commands:")
    print("  /effort [auto|low|high|xhigh]  Show or set reasoning effort")
    print("  /memories                      List persistent memories")
    print("  /remember <fact>               Save a persistent memory")
    print("  /forget <id>                   Delete a memory by ID")
    print("  /permissions                   Check macOS permissions")
    print("  /stop                          Emergency stop active turn and pending confirmations")
    print("  /listen                        Run microphone diagnostic or trigger voice listen")
    print("  /status                        Check model server health")
    print("  /quit                          Exit Alfred CLI")


def _handle_slash_command(
    line: str,
    agent: Agent,
    memory: MemoryStore,
    *,
    on_stop: Callable[[], None] | None = None,
) -> str | None:
    """Handle synchronous slash commands; return 'quit', 'status', 'listen', or None."""
    parts = line.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in {"/quit", "/exit"}:
        return "quit"
    if cmd == "/help":
        _print_help()
        return None
    if cmd == "/status":
        return "status"
    if cmd == "/listen":
        return "listen"
    if cmd == "/stop":
        if on_stop is not None:
            on_stop()
        else:
            agent.cancel()
        print("Emergency stop triggered.")
        return None
    if cmd == "/permissions":
        status = check_macos_permissions()
        print(
            f"Microphone: {'ok' if status.microphone else 'missing'} | "
            f"Accessibility: {'ok' if status.accessibility else 'missing'} | "
            f"Screen Recording: {'ok' if status.screen_recording else 'missing'}"
        )
        for tip in status.missing_instructions():
            print(f"  - {tip}")
        return None
    if cmd == "/effort":
        if not arg:
            print(f"Current effort mode: {agent.effort_mode}")
            return None
        try:
            updated = agent.set_effort_mode(arg)
            print(f"Effort mode set to: {updated}")
        except ValueError:
            modes = ", ".join(sorted(VALID_EFFORT_MODES))
            print(f"Invalid effort mode '{arg}'. Choose from: {modes}")
        return None
    if cmd == "/memories":
        facts = memory.list_memories()
        if not facts:
            print("No memories stored yet.")
        else:
            for fact in facts:
                print(f"  [{fact.id}] {fact.content}")
        return None
    if cmd == "/remember":
        if not arg:
            print("Usage: /remember <fact>")
            return None
        fact = memory.add_memory(arg)
        print(f"Remembered [{fact.id}]: {fact.content}")
        return None
    if cmd == "/forget":
        if not arg.isdigit():
            print("Usage: /forget <id>")
            return None
        removed = memory.delete_memory(int(arg))
        print("Memory removed." if removed else f"No memory found with ID {arg}.")
        return None

    print(f"Unknown command: {cmd}. Type /help for available commands.")
    return None


def _visible(text: str) -> str:
    """Return text that can't move the cursor or hide itself in a terminal."""
    return "".join(char if char.isprintable() or char in "\n\t" else "\N{REPLACEMENT CHARACTER}" for char in text)


def _parse_cli_confirm_answer(text: str) -> bool | None:
    cleaned = text.strip().lower()
    if cleaned in {"y", "yes", "allow", "approve"}:
        return True
    if cleaned in {"n", "no", "deny", "cancel"}:
        return False
    return None


def _read_line_interruptible(stop_event: threading.Event) -> str | None:
    """Read one line from stdin while allowing stop_event to abort waiting promptly."""
    if hasattr(sys.stdin, "fileno"):
        try:
            fd = sys.stdin.fileno()
        except Exception:
            fd = -1
        if fd >= 0:
            while not stop_event.is_set():
                try:
                    ready, _, _ = select.select([fd], [], [], 0.1)
                except (OSError, ValueError):
                    return None
                if ready:
                    line = sys.stdin.readline()
                    return line if line != "" else None
            return None
    return sys.stdin.readline() if not stop_event.is_set() else None


class _EmergencyStopHotkey:
    """Optional global macOS Ctrl+Opt+Q hotkey implemented via Quartz CGEventTap."""

    def __init__(self, on_trigger: Callable[[], None]) -> None:
        self._on_trigger = on_trigger
        self._thread: threading.Thread | None = None
        self._run_loop: Any | None = None
        self._quartz: Any | None = None
        self._active = False
        self._stop_requested = False

    def start(self) -> bool:
        if not is_accessibility_trusted():
            logger.debug("Skipping global Ctrl+Opt+Q hotkey (Accessibility not granted).")
            return False
        try:
            import Quartz
        except Exception:
            return False

        self._quartz = Quartz
        ready = threading.Event()
        started_ok = {"value": False}

        def _tap_callback(_proxy: Any, event_type: int, event: Any, _refcon: Any) -> Any:
            if event_type == Quartz.kCGEventKeyDown:
                keycode = Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode)
                flags = Quartz.CGEventGetFlags(event)
                required = Quartz.kCGEventFlagMaskControl | Quartz.kCGEventFlagMaskAlternate
                if keycode == _KEYCODE_Q and (flags & required) == required:
                    self._on_trigger()
            return event

        def _runner() -> None:
            mask = Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
            tap = Quartz.CGEventTapCreate(
                Quartz.kCGSessionEventTap,
                Quartz.kCGHeadInsertEventTap,
                Quartz.kCGEventTapOptionListenOnly,
                mask,
                _tap_callback,
                None,
            )
            if tap is None:
                ready.set()
                return
            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            run_loop = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(run_loop, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            self._run_loop = run_loop
            if self._stop_requested:
                ready.set()
                return
            started_ok["value"] = True
            ready.set()
            Quartz.CFRunLoopRun()

        self._thread = threading.Thread(target=_runner, name="alfred-stop-hotkey", daemon=True)
        self._thread.start()
        ready.wait(timeout=1.0)
        self._active = started_ok["value"]
        return self._active

    def stop(self) -> None:
        self._stop_requested = True
        if self._run_loop is not None and self._quartz is not None:
            try:
                self._quartz.CFRunLoopStop(self._run_loop)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._active = False


async def _iter_delta_queue(queue: asyncio.Queue[str | None]) -> AsyncIterator[str]:
    while True:
        item = await queue.get()
        if item is None:
            break
        yield item


async def _run_mic_diagnostic(settings: Settings, timeout_seconds: float = 10.0) -> None:
    """Capture one utterance from the microphone, report AEC/RMS stats, and transcribe."""
    from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE, create_audio_io
    from alfred.voice.stt import LocalSTT, SpeechSegmenter

    audio_io = create_audio_io()
    aec_label = "hardware AEC active" if audio_io.aec_active else "fallback (no hardware AEC)"
    print(f"Mic diagnostic: {aec_label}. Speak now (timeout {timeout_seconds:.0f}s)...")

    segmenter = SpeechSegmenter(sample_rate=CAPTURE_SAMPLE_RATE)
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    result_holder: dict[str, Any] = {"utterance": None, "peak_rms": 0.0}
    lock = threading.Lock()

    def _on_frame(frame: Any, rms: float) -> None:
        with lock:
            if rms > result_holder["peak_rms"]:
                result_holder["peak_rms"] = float(rms)
            if result_holder["utterance"] is not None:
                return
            utt = segmenter.push(frame, rms=rms)
            if utt is not None:
                result_holder["utterance"] = utt
                loop.call_soon_threadsafe(done.set)

    audio_io.start_capture(_on_frame)
    try:
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            with lock:
                flushed = segmenter.flush()
                if result_holder["utterance"] is None and flushed is not None:
                    result_holder["utterance"] = flushed
    finally:
        audio_io.stop_capture()

    utterance = result_holder["utterance"]
    peak_rms = result_holder["peak_rms"]
    if utterance is None:
        print(f"No speech detected (peak RMS={peak_rms:.4f}).")
        return

    duration_s = utterance.size / float(CAPTURE_SAMPLE_RATE)
    print(f"Captured {duration_s:.2f}s of audio (peak RMS={peak_rms:.4f}). Transcribing...")
    stt = LocalSTT(settings.voice.stt_model)
    transcript = await asyncio.to_thread(stt.transcribe, utterance, CAPTURE_SAMPLE_RATE)
    print(f"Transcript: {transcript or '(empty)'}")


def _build_voice_pipeline(
    settings: Settings,
    agent: Agent,
    *,
    confirm_mgr: ConfirmationManager | None = None,
    audio_io: Any | None = None,
    stt: Any | None = None,
    tts: Any | None = None,
) -> Any:
    """Construct and wire a hands-free VoicePipeline for the CLI."""
    from alfred.voice.audio_io import create_audio_io
    from alfred.voice.pipeline import VoicePipeline
    from alfred.voice.speech import SpeechDetector
    from alfred.voice.stt import LocalSTT
    from alfred.voice.tts import LocalTTS

    resolved_audio = audio_io if audio_io is not None else create_audio_io()
    resolved_stt = stt if stt is not None else LocalSTT(settings.voice.stt_model)
    resolved_tts = (
        tts
        if tts is not None
        else LocalTTS(
            voice=settings.voice.tts_voice,
            fallback_voice=settings.voice.tts_fallback_voice,
            speed=settings.voice.tts_speed,
            model_dir=settings.kokoro_model_dir,
        )
    )

    pipeline_ref: dict[str, VoicePipeline] = {}
    turn_lock = threading.Lock()
    active_turn: dict[str, Any] = {}

    def _signal_queue_end(queue: asyncio.Queue[str | None], loop: asyncio.AbstractEventLoop) -> None:
        if loop.is_closed():
            return
        try:
            if asyncio.get_running_loop() is loop:
                queue.put_nowait(None)
                return
        except RuntimeError:
            pass
        try:
            loop.call_soon_threadsafe(queue.put_nowait, None)
        except RuntimeError:
            pass

    def _cancel_active_turn() -> None:
        with turn_lock:
            state = active_turn.get("current")
            if state is None or state["done"]:
                return
            state["interrupted"] = True
            queue = state["queue"]
            loop = state["loop"]
        agent.cancel()
        if queue is not None and loop is not None:
            _signal_queue_end(queue, loop)

    async def _on_utterance(text: str) -> None:
        pipeline = pipeline_ref["pipeline"]
        loop = asyncio.get_running_loop()
        print(f"\nvoice> {text}")
        print("alfred> ", end="", flush=True)

        turn_state: dict[str, Any] = {
            "done": False,
            "interrupted": False,
            "queue": None,
            "speak_task": None,
            "loop": loop,
        }
        with turn_lock:
            active_turn["current"] = turn_state

        def _ensure_speak_started() -> asyncio.Queue[str | None] | None:
            with turn_lock:
                if turn_state["interrupted"] or turn_state["done"]:
                    return None
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
                if queue is not None:
                    return queue
                queue = asyncio.Queue()
                turn_state["queue"] = queue
                speak_task = asyncio.create_task(pipeline.speak_stream(_iter_delta_queue(queue)))
                turn_state["speak_task"] = speak_task

            def _cancel_agent_if_interrupted(_task: asyncio.Task[None]) -> None:
                with turn_lock:
                    if turn_state["done"]:
                        return
                    turn_state["interrupted"] = True
                agent.cancel()

            speak_task.add_done_callback(_cancel_agent_if_interrupted)
            return queue

        def _on_delta(delta: str) -> None:
            print(delta, end="", flush=True)
            with turn_lock:
                interrupted = turn_state["interrupted"]
                speak_task: asyncio.Task[None] | None = turn_state["speak_task"]
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
            if interrupted:
                agent.cancel()
                return
            if speak_task is not None and speak_task.done():
                with turn_lock:
                    turn_state["interrupted"] = True
                agent.cancel()
                return
            if queue is None:
                if not delta.strip():
                    return
                queue = _ensure_speak_started()
                if queue is None:
                    agent.cancel()
                    return
            queue.put_nowait(delta)

        def _on_tool_call(tc: ToolCallRequest) -> None:
            print(f"\n[tool] {tc.name}", flush=True)

        try:
            await agent.run_turn(
                text,
                input_source="voice",
                on_delta=_on_delta,
                on_tool_call=_on_tool_call,
            )
        finally:
            with turn_lock:
                turn_state["done"] = True
                if active_turn.get("current") is turn_state:
                    active_turn.pop("current", None)
                queue = turn_state["queue"]
                speak_task = turn_state["speak_task"]
            if queue is not None:
                queue.put_nowait(None)
            if speak_task is not None:
                try:
                    await speak_task
                except asyncio.CancelledError:
                    pass
            print()

    def _on_confirm_decision(request_id: str, approved: bool, source: str) -> None:
        if confirm_mgr is not None:
            confirm_mgr.resolve(request_id, approved, source)

    def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "error":
            print(f"\n[voice error: {payload.get('source')}] {payload.get('message')}")
        elif (
            event_type == "state_changed"
            and payload.get("previous") == "thinking"
            and payload.get("state") in {"listening", "stopped"}
        ):
            _cancel_active_turn()

    pipeline = VoicePipeline(
        settings,
        resolved_audio,
        stt=resolved_stt,
        tts=resolved_tts,
        speech_detector=SpeechDetector(),
        on_utterance=_on_utterance,
        on_confirm_decision=_on_confirm_decision,
        on_event=_on_event,
        on_interrupt=_cancel_active_turn,
    )
    pipeline_ref["pipeline"] = pipeline
    return pipeline


def _cancel_task_threadsafe(task: asyncio.Task[None]) -> None:
    """Cancel an asyncio task safely from either its owning loop thread or another thread."""
    if task.done():
        return
    task_loop = task.get_loop()
    if task_loop.is_closed():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is task_loop:
        task.cancel()
        return
    try:
        task_loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        pass


class _CLIRuntimeCoordinator:
    """Coordinates CLI confirmation prompts, voice confirmation tasks, and emergency stop."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self.pipeline: Any | None = None
        self.confirm_mgr: ConfirmationManager | None = None
        self.coding_manager: CodingJobManager | None = None
        self._lock = threading.Lock()
        self._active_id: str | None = None
        self._stop_event: threading.Event | None = None
        self._repl_busy = False
        self._confirm_tasks: dict[str, asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()

    @property
    def active_confirm_id(self) -> str | None:
        with self._lock:
            return self._active_id

    def set_repl_busy(self, busy: bool) -> None:
        with self._lock:
            self._repl_busy = bool(busy)

    def _track_bg(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            self._bg_tasks.add(task)

        def _discard(done: asyncio.Task[None]) -> None:
            with self._lock:
                self._bg_tasks.discard(done)

        task.add_done_callback(_discard)

    def _stop_prompt_waiter(self, request_id: str | None = None) -> None:
        with self._lock:
            if request_id is not None and self._active_id != request_id:
                return
            stop_ev = self._stop_event
            self._active_id = None
            self._stop_event = None
        if stop_ev is not None:
            stop_ev.set()

    def _pop_and_cancel_confirm_task(self, request_id: str) -> None:
        with self._lock:
            task = self._confirm_tasks.pop(request_id, None)
        if task is not None:
            _cancel_task_threadsafe(task)

    def _cancel_all_confirm_tasks(self) -> None:
        with self._lock:
            tasks = list(self._confirm_tasks.values())
            self._confirm_tasks.clear()
        for task in tasks:
            _cancel_task_threadsafe(task)

    async def _enter_voice_confirm(
        self, request_id: str, speech: str, destructive: bool, needs_review: bool = False
    ) -> None:
        current = asyncio.current_task()
        try:
            with self._lock:
                if self._active_id != request_id:
                    return
                pipeline = self.pipeline
            if pipeline is None:
                return
            review = {"can_approve": False} if needs_review else {}
            await pipeline.enter_confirmation(
                request_id, speech, destructive=destructive, **review
            )
        except asyncio.CancelledError:
            return
        finally:
            with self._lock:
                if self._confirm_tasks.get(request_id) is current:
                    self._confirm_tasks.pop(request_id, None)

    async def _prompt_cli_confirm(self, req: ConfirmRequest, stop_ev: threading.Event) -> None:
        raw = await asyncio.to_thread(_read_line_interruptible, stop_ev)
        if stop_ev.is_set():
            return
        mgr = self.confirm_mgr
        if mgr is None:
            return
        if raw is None:
            mgr.resolve(req.request_id, False, "cli")
            return
        decision = _parse_cli_confirm_answer(raw)
        if decision is None:
            print("[confirm] Unrecognized response; denying.", flush=True)
            mgr.resolve(req.request_id, False, "cli")
        else:
            mgr.resolve(req.request_id, decision, "cli")

    async def on_confirm_request(self, req: ConfirmRequest) -> None:
        tag = "CONFIRM - DESTRUCTIVE" if req.destructive else "CONFIRM"
        print(f"\n[{tag}] {req.tool_name}: {req.summary}", flush=True)
        if req.message is not None:
            for item in req.message.fields:
                print(f"{item.label}: {_visible(item.value)}")
            for warning in req.message.warnings:
                print(f"! {warning}", flush=True)
        stop_ev = threading.Event()
        with self._lock:
            self._active_id = req.request_id
            self._stop_event = stop_ev
            repl_busy = self._repl_busy
            pipeline = self.pipeline

        prompt_hint = "[y/N] " if req.destructive else "[y/n] "
        if pipeline is not None:
            speech = confirmation_speech(req)
            enter_task = asyncio.create_task(
                self._enter_voice_confirm(
                    req.request_id, speech, req.destructive, req.needs_review
                )
            )
            should_cancel = False
            with self._lock:
                if self._active_id == req.request_id:
                    self._confirm_tasks[req.request_id] = enter_task
                else:
                    should_cancel = True
            if should_cancel:
                enter_task.cancel()
            else:
                self._track_bg(enter_task)
            how = "Type" if req.needs_review else "Approve via voice or type"
            print(f"{how} {prompt_hint}", end="", flush=True)
        else:
            print(f"Approve? {prompt_hint}", end="", flush=True)

        if repl_busy:
            self._track_bg(asyncio.create_task(self._prompt_cli_confirm(req, stop_ev)))

    def on_confirm_resolved(self, request_id: str, approved: bool, source: str) -> None:
        self._stop_prompt_waiter(request_id)
        self._pop_and_cancel_confirm_task(request_id)
        pipeline = self.pipeline
        if pipeline is not None:
            pipeline.exit_confirmation()
        outcome = "approved" if approved else "denied"
        print(f"\n[confirm] {outcome} ({source})", flush=True)

    def emergency_stop(self) -> None:
        self.agent.cancel()
        if self.confirm_mgr is not None:
            self.confirm_mgr.cancel_all()
        self._stop_prompt_waiter()
        self._cancel_all_confirm_tasks()
        pipeline = self.pipeline
        if pipeline is not None:
            try:
                from alfred.voice.pipeline import VoiceState

                pipeline.interrupt(VoiceState.IDLE)
            except Exception:
                pass
        if self.coding_manager is not None:
            self._track_bg(asyncio.create_task(self._cancel_coding_jobs(self.coding_manager)))

    @staticmethod
    async def _cancel_coding_jobs(manager: CodingJobManager) -> None:
        await manager.cancel_all()


async def _run_cli(args: argparse.Namespace) -> int:
    settings = load_settings(Path(args.config) if args.config else None)
    if args.effort:
        settings.effort_mode = args.effort

    memory = MemoryStore(settings.db_path)
    client = LLMClient(settings)
    loop = asyncio.get_running_loop()

    # Placeholder agent is replaced immediately after registry construction.
    coordinator = _CLIRuntimeCoordinator(agent=None)  # type: ignore[arg-type]

    confirm_mgr = ConfirmationManager(
        timeout_seconds=float(settings.safety.confirm_timeout_seconds),
        on_request=coordinator.on_confirm_request,
        on_resolved=coordinator.on_confirm_resolved,
    )
    coordinator.confirm_mgr = confirm_mgr

    guard = SafetyGuard(settings)
    rex_client = RexClient(settings, guard)
    coding_manager = CodingJobManager(settings, memory, guard, rex_client)
    coordinator.coding_manager = coding_manager
    registry, confirm_mgr = build_tool_registry(
        settings,
        memory,
        client=client,
        confirm_mgr=confirm_mgr,
        rex_client=rex_client,
        coding_manager=coding_manager,
    )
    await coding_manager.start()
    mcp_manager = MCPManager(settings.mcp_config_path, safety_guard=registry.safety_guard)
    if registry.services is not None:
        registry.services.servers = mcp_manager.servers
    await mcp_manager.start(registry)
    agent = Agent(client=client, memory=memory, settings=settings, registry=registry)
    coordinator.agent = agent

    def _schedule_emergency_stop() -> None:
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(coordinator.emergency_stop)
        except RuntimeError:
            pass

    hotkey = _EmergencyStopHotkey(_schedule_emergency_stop)
    hotkey_active = False

    def _on_tool_call(tc: ToolCallRequest) -> None:
        print(f"\n[tool] {tc.name}", flush=True)

    try:
        if args.once:
            coordinator.set_repl_busy(True)
            try:
                await agent.run_turn(
                    args.once,
                    input_source="text",
                    on_delta=lambda d: print(d, end="", flush=True),
                    on_tool_call=_on_tool_call,
                    on_draft_discarded=lambda: print(" [draft withdrawn]", end="", flush=True),
                )
            finally:
                coordinator.set_repl_busy(False)
            print()
            return 0

        hotkey_active = hotkey.start()
        status = await client.check_health()
        if status.online:
            vision = {True: "yes", False: "no", None: "unknown"}[status.vision]
            vision_badge = f"vision={vision}"
            print(
                f"Alfred CLI ready | Model server: online ({status.model}, {vision_badge}) "
                f"| effort={agent.effort_mode} | tools={len(registry.tools)}"
            )
            if status.error:
                print(f"Warning: {status.error}")
        else:
            print(
                f"Alfred CLI ready | Model server: offline ({status.error or 'unreachable'}) "
                f"| effort={agent.effort_mode} | tools={len(registry.tools)}"
            )

        if hotkey_active:
            print("Emergency stop hotkey active: Ctrl+Opt+Q (or /stop).")
        else:
            print("Emergency stop command: /stop (grant Accessibility for Ctrl+Opt+Q hotkey).")

        if args.voice:
            pipeline = _build_voice_pipeline(settings, agent, confirm_mgr=confirm_mgr)
            coordinator.pipeline = pipeline
            await pipeline.start()
            aec_badge = "AEC=on" if pipeline.audio_io.aec_active else "AEC=off"
            print(
                f"Voice enabled | wake='{settings.voice.wake_word}' | {aec_badge} "
                "| /listen to trigger manually"
            )

        print("Type a message or /help for commands.")

        while True:
            try:
                line = await asyncio.to_thread(input, "\nyou> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break

            text = line.strip()
            if not text:
                continue

            if text.startswith("/"):
                action = _handle_slash_command(
                    text, agent, memory, on_stop=coordinator.emergency_stop
                )
                if action == "quit":
                    break
                if action == "status":
                    health = await client.check_health()
                    print(health.model_dump())
                elif action == "listen":
                    pipeline = coordinator.pipeline
                    if pipeline is not None:
                        pipeline.trigger_listen()
                        print("Listening... speak now.")
                    else:
                        await _run_mic_diagnostic(settings)
                continue

            pending_id = coordinator.active_confirm_id
            if pending_id is not None:
                parsed = _parse_cli_confirm_answer(text)
                if parsed is not None:
                    confirm_mgr.resolve(pending_id, parsed, "cli")
                    continue

            print("alfred> ", end="", flush=True)
            coordinator.set_repl_busy(True)
            try:
                await agent.run_turn(
                    text,
                    input_source="text",
                    on_delta=lambda d: print(d, end="", flush=True),
                    on_tool_call=_on_tool_call,
                    on_draft_discarded=lambda: print(" [draft withdrawn]", end="", flush=True),
                )
            finally:
                coordinator.set_repl_busy(False)
            print()
    finally:
        hotkey.stop()
        coordinator.emergency_stop()
        await coding_manager.aclose()
        await mcp_manager.aclose()
        pipeline = coordinator.pipeline
        if pipeline is not None:
            await pipeline.stop()
        await client.aclose()

    return 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for the standalone alfred-cli command."""
    add_usual_tool_folders()
    parser = argparse.ArgumentParser(description="Alfred standalone CLI")
    parser.add_argument("--config", type=str, default=None, help="Path to settings.yaml")
    parser.add_argument(
        "--effort",
        choices=sorted(VALID_EFFORT_MODES),
        default=None,
        help="Override reasoning effort mode",
    )
    parser.add_argument("--once", type=str, default=None, help="Run a single turn and exit")
    parser.add_argument(
        "--voice",
        action="store_true",
        help="Enable hands-free voice loop (wake word, STT, TTS, barge-in)",
    )
    parsed = parser.parse_args(argv)
    return asyncio.run(_run_cli(parsed))


if __name__ == "__main__":
    sys.exit(main())
