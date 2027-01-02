"""Coordinates turns, confirmations, speech and emergency stop for the server."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from typing import Any

from alfred.brain.agent import Agent
from alfred.brain.client import ToolCallRequest
from alfred.config import Settings
from alfred.server.ws import EventBus
from alfred.tools.coding import CodingJobManager
from alfred.tools.safety import ConfirmRequest, ConfirmationManager, confirmation_speech
from alfred.tools.websites import Websites
from alfred.voice.pipeline import VoicePipeline, VoiceState

logger = logging.getLogger(__name__)


async def _iter_delta_queue(queue: asyncio.Queue[str | None]) -> AsyncIterator[str]:
    while True:
        item = await queue.get()
        if item is None:
            break
        yield item


def _cancel_task_threadsafe(task: asyncio.Task[Any]) -> None:
    if task.done():
        return
    try:
        task_loop = task.get_loop()
    except RuntimeError:
        return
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


class ServerRuntime:
    """Coordinates confirmations, active chat/voice turns, and emergency stop on the server."""

    def __init__(
        self,
        *,
        event_bus: EventBus,
        agent: Agent,
        confirm_mgr: ConfirmationManager,
        voice_pipeline: Any | None = None,
        coding_manager: CodingJobManager | None = None,
        websites: Websites | None = None,
    ) -> None:
        self.event_bus = event_bus
        self.websites = websites
        self.coding_manager = coding_manager
        self.agent = agent
        self.confirm_mgr = confirm_mgr
        self.voice_pipeline = voice_pipeline
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._active_confirm_id: str | None = None
        self._confirm_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_chat_tasks: set[asyncio.Task[Any]] = set()
        self._stopped_chat_tasks: set[asyncio.Task[Any]] = set()
        self._active_voice_turn: dict[str, Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.event_bus.bind_loop(loop)

    def track_bg(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._bg_tasks.add(task)

        def _discard(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._bg_tasks.discard(done)

        task.add_done_callback(_discard)

    def register_chat_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._active_chat_tasks.add(task)

    def unregister_chat_task(self, task: asyncio.Task[Any]) -> bool:
        """Remove task and return True if emergency_stop cancelled it."""
        with self._lock:
            self._active_chat_tasks.discard(task)
            was_stopped = task in self._stopped_chat_tasks
            self._stopped_chat_tasks.discard(task)
            return was_stopped

    def is_sole_active_chat_task(self, task: asyncio.Task[Any]) -> bool:
        """Return True if task is the only currently registered active chat task."""
        with self._lock:
            return self._active_chat_tasks == {task}

    def has_active_turn(self) -> bool:
        """Return True if a text chat turn or voice turn is currently in progress."""
        with self._lock:
            voice_active = (
                self._active_voice_turn is not None
                and not self._active_voice_turn["done"]
            )
            return bool(self._active_chat_tasks) or voice_active

    def consume_stopped_flag(self, task: asyncio.Task[Any]) -> bool:
        with self._lock:
            if task in self._stopped_chat_tasks:
                self._stopped_chat_tasks.discard(task)
                return True
            return False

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

    def cancel_active_voice_turn(self) -> None:
        with self._lock:
            state = self._active_voice_turn
            if state is None or state["done"]:
                return
            if self._active_confirm_id is not None or state.get("confirm_active"):
                return
            state["interrupted"] = True
            queue = state["queue"]
            loop = state["loop"]
        self.agent.cancel()
        if queue is not None and loop is not None:
            _signal_queue_end(queue, loop)

    async def _enter_voice_confirm(
        self, request_id: str, speech: str, destructive: bool, needs_review: bool = False
    ) -> None:
        current = asyncio.current_task()
        try:
            with self._lock:
                if self._active_confirm_id != request_id:
                    return
                pipeline = self.voice_pipeline
            if pipeline is None or not pipeline.enabled:
                return
            review = {"can_approve": False} if needs_review else {}
            await pipeline.enter_confirmation(
                request_id, speech, destructive=destructive, **review
            )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Voice confirmation prompt failed for %s", request_id)
        finally:
            with self._lock:
                if self._confirm_tasks.get(request_id) is current:
                    self._confirm_tasks.pop(request_id, None)

    async def on_confirm_request(self, req: ConfirmRequest) -> None:
        old_queue: asyncio.Queue[str | None] | None = None
        old_loop: asyncio.AbstractEventLoop | None = None
        with self._lock:
            self._active_confirm_id = req.request_id
            pipeline = self.voice_pipeline
            target_loop = self._loop
            if pipeline is not None and pipeline.enabled:
                active_turn = self._active_voice_turn
                if active_turn is not None and not active_turn["done"]:
                    active_turn["confirm_active"] = True
                    active_speak = active_turn["speak_task"]
                    if active_speak is not None:
                        active_turn["preempted_tasks"].add(active_speak)
                        active_turn["speak_task"] = None
                    old_queue = active_turn["queue"]
                    active_turn["queue"] = None
                    old_loop = active_turn["loop"]

        if old_queue is not None and old_loop is not None:
            _signal_queue_end(old_queue, old_loop)

        await self.event_bus.broadcast("confirm_request", req.model_dump())

        if pipeline is None or not pipeline.enabled:
            return

        speech = confirmation_speech(req)

        def _spawn() -> None:
            task = asyncio.create_task(
                self._enter_voice_confirm(
                    req.request_id, speech, req.destructive, req.needs_review
                )
            )
            should_cancel = False
            with self._lock:
                if self._active_confirm_id == req.request_id:
                    self._confirm_tasks[req.request_id] = task
                else:
                    should_cancel = True
            if should_cancel:
                task.cancel()
            else:
                self.track_bg(task)

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if target_loop is not None and not target_loop.is_closed() and running_loop is not target_loop:
            target_loop.call_soon_threadsafe(_spawn)
        else:
            _spawn()

    async def on_confirm_resolved(self, request_id: str, approved: bool, source: str) -> None:
        with self._lock:
            if self._active_confirm_id == request_id:
                self._active_confirm_id = None
            active_turn = self._active_voice_turn
            if active_turn is not None:
                active_turn["confirm_active"] = self._active_confirm_id is not None
            pipeline = self.voice_pipeline

        self._pop_and_cancel_confirm_task(request_id)
        if pipeline is not None:
            try:
                pipeline.exit_confirmation()
            except Exception:
                logger.debug("Ignoring exit_confirmation error during resolution", exc_info=True)

        await self.event_bus.broadcast(
            "confirm_resolved",
            {"request_id": request_id, "approved": approved, "source": source},
        )

    async def handle_voice_utterance(self, text: str) -> None:
        pipeline = self.voice_pipeline
        if pipeline is None:
            return
        loop = asyncio.get_running_loop()
        session_id = self.agent.session_id

        turn_state: dict[str, Any] = {
            "done": False,
            "interrupted": False,
            "confirm_active": False,
            "preempted_tasks": set(),
            "queue": None,
            "speak_task": None,
            "loop": loop,
        }
        with self._lock:
            turn_state["confirm_active"] = self._active_confirm_id is not None
            self._active_voice_turn = turn_state

        def _ensure_speak_started() -> asyncio.Queue[str | None] | None:
            with self._lock:
                if (
                    turn_state["interrupted"]
                    or turn_state["done"]
                    or turn_state["confirm_active"]
                    or self._active_confirm_id is not None
                ):
                    return None
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
                if queue is not None:
                    return queue
                queue = asyncio.Queue()
                turn_state["queue"] = queue
                speak_task = asyncio.create_task(pipeline.speak_stream(_iter_delta_queue(queue)))
                turn_state["speak_task"] = speak_task

            def _cancel_agent_if_interrupted(done_task: asyncio.Task[None]) -> None:
                with self._lock:
                    if (
                        turn_state["done"]
                        or done_task in turn_state["preempted_tasks"]
                        or turn_state["confirm_active"]
                        or self._active_confirm_id is not None
                    ):
                        return
                    turn_state["interrupted"] = True
                self.agent.cancel()

            speak_task.add_done_callback(_cancel_agent_if_interrupted)
            return queue

        async def _on_delta(delta: str) -> None:
            await self.event_bus.broadcast(
                "token_delta", {"delta": delta, "session_id": self.agent.session_id or session_id}
            )
            with self._lock:
                interrupted = turn_state["interrupted"]
                confirm_active = bool(
                    turn_state["confirm_active"] or self._active_confirm_id is not None
                )
                speak_task: asyncio.Task[None] | None = turn_state["speak_task"]
                queue: asyncio.Queue[str | None] | None = turn_state["queue"]
            if interrupted:
                self.agent.cancel()
                return
            if confirm_active:
                return
            if speak_task is not None and speak_task.done():
                with self._lock:
                    if (
                        speak_task in turn_state["preempted_tasks"]
                        or turn_state["confirm_active"]
                        or self._active_confirm_id is not None
                    ):
                        return
                    turn_state["interrupted"] = True
                self.agent.cancel()
                return
            if queue is None:
                if not delta.strip():
                    return
                queue = _ensure_speak_started()
                if queue is None:
                    with self._lock:
                        still_confirming = bool(
                            turn_state["confirm_active"] or self._active_confirm_id is not None
                        )
                    if not still_confirming:
                        self.agent.cancel()
                    return
            queue.put_nowait(delta)

        async def _on_tool_call(tc: ToolCallRequest) -> None:
            await self.event_bus.broadcast(
                "tool_call",
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments_json": tc.arguments_json,
                    "summary": self.agent.describe_call(tc),
                    "session_id": self.agent.session_id or session_id,
                },
            )

        async def _on_step(step: dict[str, Any]) -> None:
            await self.event_bus.broadcast(
                "tool_result",
                {"step": step, "session_id": self.agent.session_id or session_id},
            )

        async def _on_new_chat(new_id: str | None, request: str) -> None:
            nonlocal session_id
            session_id = new_id
            await self.event_bus.broadcast(
                "new_chat", {"session_id": new_id, "request": request}
            )

        reply = ""
        try:
            reply = await self.agent.run_turn(
                text,
                input_source="voice",
                on_delta=_on_delta,
                on_tool_call=_on_tool_call,
                on_step=_on_step,
                on_new_chat=_on_new_chat,
            )
        finally:
            with self._lock:
                turn_state["done"] = True
                interrupted = bool(turn_state["interrupted"])
                if self._active_voice_turn is turn_state:
                    self._active_voice_turn = None
                queue = turn_state["queue"]
                speak_task = turn_state["speak_task"]
                preempted_tasks = list(turn_state["preempted_tasks"])
                turn_state["preempted_tasks"].clear()
            if queue is not None:
                queue.put_nowait(None)
            tasks_to_wait = [t for t in (*preempted_tasks, speak_task) if t is not None]
            if tasks_to_wait:
                await asyncio.gather(*tasks_to_wait, return_exceptions=True)
            await self.event_bus.broadcast(
                "turn_complete",
                {
                    "reply": reply,
                    "session_id": self.agent.session_id or session_id,
                    "cancelled": interrupted,
                    "sources": self.agent.memory.get_last_sources(
                        self.agent.session_id or session_id
                    ),
                },
            )

    async def handle_voice_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if (
            event_type == "state_changed"
            and payload.get("previous") == "thinking"
            and payload.get("state") in {"listening", "stopped"}
        ):
            self.cancel_active_voice_turn()
        if event_type == "audio_level":
            with self._lock:
                pipeline = self.voice_pipeline
            if pipeline is not None and pipeline.state == VoiceState.STOPPED:
                return
            if payload.get("state") == VoiceState.STOPPED.value:
                return
        await self.event_bus.broadcast(event_type, payload)

    async def emergency_stop(self, *, emit_event: bool = True) -> int:
        self.agent.cancel()
        cancelled_confirms = self.confirm_mgr.cancel_all()

        with self._lock:
            self._active_confirm_id = None
            if self._active_voice_turn is not None:
                self._active_voice_turn["confirm_active"] = False
            chat_tasks = list(self._active_chat_tasks)
            self._stopped_chat_tasks.update(chat_tasks)
            pipeline = self.voice_pipeline

        self.cancel_active_voice_turn()
        self._cancel_all_confirm_tasks()
        for task in chat_tasks:
            _cancel_task_threadsafe(task)

        if pipeline is not None:
            try:
                pipeline.interrupt(VoiceState.STOPPED)
            except Exception:
                logger.debug("Ignoring voice interrupt error during emergency stop", exc_info=True)

        if emit_event:
            await self.event_bus.broadcast("state_changed", {"state": "stopped"})

        if self.websites is not None:
            try:
                await self.websites.close()
            except Exception:
                logger.exception("Failed to close Alfred's browser window during emergency stop")

        if self.coding_manager is not None:
            try:
                await self.coding_manager.cancel_all()
            except Exception:
                logger.exception("Failed to cancel coding jobs during emergency stop")
        return cancelled_confirms


def build_server_voice_pipeline(
    settings: Settings,
    runtime: ServerRuntime,
    *,
    audio_io: Any | None = None,
    stt: Any | None = None,
    tts: Any | None = None,
) -> VoicePipeline:
    from alfred.voice.audio_io import create_audio_io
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

    def _on_confirm_decision(request_id: str, approved: bool, source: str) -> None:
        runtime.confirm_mgr.resolve(request_id, approved, source)

    return VoicePipeline(
        settings,
        resolved_audio,
        stt=resolved_stt,
        tts=resolved_tts,
        speech_detector=SpeechDetector(),
        on_utterance=runtime.handle_voice_utterance,
        on_confirm_decision=_on_confirm_decision,
        on_event=runtime.handle_voice_event,
        on_interrupt=runtime.cancel_active_voice_turn,
    )
