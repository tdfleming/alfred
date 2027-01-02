"""Voice pipeline state machine with follow-up window, AEC barge-in, and voice confirmation."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from enum import Enum
from typing import Any

import numpy as np

from alfred.config import Settings
from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE, AudioIO, compute_rms, to_mono_f32
from alfred.voice.speech import SpeechDetector
from alfred.voice.stt import LocalSTT, NoiseFloor, SpeechSegmenter
from alfred.voice.tts import LocalTTS, SentenceBuffer
from alfred.voice.wake import SENSITIVITY, WakeWordMatcher, parse_voice_confirmation

logger = logging.getLogger(__name__)

UtteranceCallback = Callable[[str], Awaitable[None] | None]
ConfirmDecisionCallback = Callable[[str, bool, str], Awaitable[None] | None]
EventCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]
InterruptCallback = Callable[[], Awaitable[None] | None]

_PLAYBACK_POLL_SECONDS = 0.025
_MAX_CONFIRM_REPROMPTS = 2
# A short "stop" has to be enough. Without speech detection, so would a cough.
_BARGE_IN_SPEECH_MS = 160
_CONFIRM_REPROMPT_COOLDOWN_S = 2.5
_CONFIRM_REPROMPT_TEXT = "Didn't catch that. Please say allow, deny, or click the button."
_REVIEW_REPROMPT_TEXT = "I can't take a yes for this one by voice. Please check it on the screen, or say no."
_DESTRUCTIVE_CONFIRM_REPROMPT_TEXT = (
    "Didn't catch that. Please say yes confirm, no cancel, or click the button."
)


class VoiceState(str, Enum):
    """Voice interaction state machine states."""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    STOPPED = "stopped"


async def _iter_chunks(text_iter: AsyncIterator[str] | Iterable[str]) -> AsyncIterator[str]:
    if hasattr(text_iter, "__aiter__"):
        async for chunk in text_iter:  # type: ignore[union-attr]
            yield chunk
    else:
        for chunk in text_iter:  # type: ignore[union-attr]
            yield chunk


class VoicePipeline:
    """Coordinates full-duplex audio capture, wake word, STT, TTS streaming, and barge-in."""

    def __init__(
        self,
        settings: Settings,
        audio_io: AudioIO,
        stt: LocalSTT | None = None,
        tts: LocalTTS | None = None,
        *,
        on_utterance: UtteranceCallback | None = None,
        on_confirm_decision: ConfirmDecisionCallback | None = None,
        on_event: EventCallback | None = None,
        on_interrupt: InterruptCallback | None = None,
        wake_matcher: WakeWordMatcher | None = None,
        segmenter: SpeechSegmenter | None = None,
        speech_detector: SpeechDetector | None = None,
        vad_threshold: float = 0.015,
        level_fps: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.audio_io = audio_io
        self.stt = stt
        self.tts = tts
        self.on_utterance = on_utterance
        self.on_confirm_decision = on_confirm_decision
        self.on_event = on_event
        self.on_interrupt = on_interrupt
        self.wake_matcher = wake_matcher or self._make_wake_matcher()
        self._speech_detector = speech_detector
        self.vad_threshold = float(vad_threshold)
        self._segmenter = segmenter or SpeechSegmenter(
            sample_rate=CAPTURE_SAMPLE_RATE,
            rms_threshold=self.vad_threshold,
        )
        self._noise_floor = NoiseFloor()
        self._level_interval = 1.0 / max(1.0, float(level_fps))
        self._clock = clock

        self._lock = threading.RLock()
        self._state = VoiceState.STOPPED
        self._enabled = True
        self._started = False
        self._capture_active = False
        self._loop: asyncio.AbstractEventLoop | None = None

        self._last_level_emit = -self._level_interval
        self._barge_in_speech_ms = 0.0
        self._barge_in_buffer: list[tuple[np.ndarray, float]] = []

        self._listen_deadline: float | None = None
        self._listen_source = "wake_followup"
        self._listen_gen = 0
        self._followup_task: asyncio.Task[None] | None = None

        self._speak_generation = 0
        self._speaking_confirmation = False

        self._confirm_request_id: str | None = None
        self._confirm_destructive = False
        self._confirm_can_approve = True
        self._confirm_reprompt_count = 0
        self._last_confirm_reprompt_at = float("-inf")

        self._utterance_gen = 0
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def reload_listening(self) -> None:
        """Apply changed wake word and speech detection settings."""
        self.wake_matcher = self._make_wake_matcher()
        self._ready_speech_detector()

    def _ready_speech_detector(self) -> None:
        """Load the model before sound arrives, and forget what it heard before a gap."""
        if self._speech_detector is not None and self.settings.voice.listen_for == "speech":
            self._speech_detector.load()
            with self._lock:
                self._speech_detector.reset()

    def _make_wake_matcher(self) -> WakeWordMatcher:
        voice = self.settings.voice
        return WakeWordMatcher(
            wake_word=voice.wake_word,
            aliases=voice.aliases,
            max_distance=SENSITIVITY[voice.wake_sensitivity],
        )

    @property
    def speech_detection(self) -> str:
        """How sound is judged now: "speech", "loudness", or "failed" if the model can't run."""
        if self._speech_detector is None or self.settings.voice.listen_for != "speech":
            return "loudness"
        return "failed" if self._speech_detector.failed else "speech"

    def _judge_speech(self, frame: np.ndarray, loud: bool) -> tuple[bool, int]:
        """Return whether this is speech, and how long it must last to interrupt Alfred."""
        needed = self.settings.voice.barge_in_min_speech_ms
        if self.speech_detection == "speech":
            heard = self._speech_detector.hears_speech(frame, loud)
            if heard is not None:
                return heard, min(needed, _BARGE_IN_SPEECH_MS)
        return loud, needed

    @property
    def state(self) -> VoiceState:
        """Current voice pipeline state."""
        with self._lock:
            return self._state

    @property
    def enabled(self) -> bool:
        """Whether hands-free voice listening is enabled."""
        with self._lock:
            return self._enabled

    async def start(self) -> None:
        """Attach to the running event loop and start microphone capture."""
        loop = asyncio.get_running_loop()
        self._ready_speech_detector()
        should_capture = False
        with self._lock:
            self._loop = loop
            self._started = True
            self._enabled = True
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()
            if not self._capture_active:
                self._capture_active = True
                should_capture = True

        if should_capture:
            try:
                self.audio_io.start_capture(self.handle_audio_frame)
            except Exception:
                with self._lock:
                    self._capture_active = False
                raise

        self._set_state(VoiceState.IDLE)

    async def stop(self) -> None:
        """Stop capture, playback, TTS synthesis, and background tasks cleanly."""
        with self._lock:
            self._enabled = False
            self._started = False
            self._speak_generation += 1
            self._speaking_confirmation = False
            self._listen_gen += 1
            self._listen_deadline = None
            self._confirm_request_id = None
            self._confirm_destructive = False
            self._confirm_reprompt_count = 0
            self._last_confirm_reprompt_at = float("-inf")
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()
            was_capturing = self._capture_active
            self._capture_active = False
            followup = self._followup_task
            self._followup_task = None
            tasks = list(self._bg_tasks)
            self._bg_tasks.clear()

        self._safe_stop_audio_and_tts()
        if was_capturing:
            try:
                self.audio_io.stop_capture()
            except Exception:
                logger.debug("Ignoring stop_capture error during shutdown", exc_info=True)

        if followup is not None:
            _cancel_task(followup)
            tasks.append(followup)
        for task in tasks:
            _cancel_task(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._set_state(VoiceState.STOPPED)

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable voice capture and state transitions."""
        target_enabled = bool(enabled)
        start_cap = False
        stop_cap = False
        tasks_to_cancel: list[asyncio.Task[None]] = []

        with self._lock:
            if target_enabled == self._enabled:
                if target_enabled and self._started and self._state == VoiceState.STOPPED:
                    self._barge_in_speech_ms = 0.0
                    self._barge_in_buffer.clear()
                    self._segmenter.reset()
                    if not self._capture_active:
                        self._capture_active = True
                        start_cap = True
                else:
                    return
            else:
                self._enabled = target_enabled
                if not target_enabled:
                    self._speak_generation += 1
                    self._speaking_confirmation = False
                    self._listen_gen += 1
                    self._listen_deadline = None
                    self._confirm_request_id = None
                    self._confirm_destructive = False
                    self._confirm_reprompt_count = 0
                    self._last_confirm_reprompt_at = float("-inf")
                    self._barge_in_speech_ms = 0.0
                    self._barge_in_buffer.clear()
                    self._segmenter.reset()
                    if self._capture_active:
                        self._capture_active = False
                        stop_cap = True
                    if self._followup_task is not None:
                        tasks_to_cancel.append(self._followup_task)
                        self._followup_task = None
                elif self._started and not self._capture_active:
                    self._capture_active = True
                    start_cap = True

        if not target_enabled:
            self._safe_stop_audio_and_tts()
            if stop_cap:
                try:
                    self.audio_io.stop_capture()
                except Exception:
                    logger.debug("Ignoring stop_capture error on disable", exc_info=True)
            for task in tasks_to_cancel:
                _cancel_task(task)
            self._set_state(VoiceState.STOPPED)
        else:
            if start_cap:
                self._ready_speech_detector()
                try:
                    self.audio_io.start_capture(self.handle_audio_frame)
                except Exception:
                    with self._lock:
                        self._capture_active = False
                        self._enabled = False
                    raise
            self._set_state(VoiceState.IDLE)

    def trigger_listen(self) -> None:
        """Tap-to-listen / tap-to-interrupt handler (e.g., Option+Space)."""
        with self._lock:
            if not self._enabled:
                return
            current = self._state
            started = self._started
            confirm_active = self._confirm_request_id is not None

        if current == VoiceState.SPEAKING:
            self.interrupt(VoiceState.AWAITING_CONFIRMATION if confirm_active else VoiceState.LISTENING)
            return

        if current == VoiceState.AWAITING_CONFIRMATION:
            with self._lock:
                self._segmenter.reset()
            return

        if current == VoiceState.STOPPED:
            if not started:
                return
            self._enter_listening_window(source="hotkey", allow_from_stopped=True)
            return

        self._enter_listening_window(source="hotkey")

    def interrupt(self, next_state: VoiceState = VoiceState.LISTENING) -> bool:
        """Immediately halt playback and TTS synthesis and transition state.

        Returns False if the pipeline is disabled or stopped (no-op).
        """
        followup_to_cancel: asyncio.Task[None] | None = None
        with self._lock:
            if not self._enabled or self._state == VoiceState.STOPPED:
                return False
            self._speak_generation += 1
            self._speaking_confirmation = False
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()
            confirm_active = self._confirm_request_id is not None
            if next_state == VoiceState.LISTENING and confirm_active:
                target = VoiceState.AWAITING_CONFIRMATION
            else:
                target = next_state

            if target == VoiceState.STOPPED:
                self._confirm_request_id = None
                self._confirm_destructive = False
                self._confirm_reprompt_count = 0
                self._last_confirm_reprompt_at = float("-inf")

            if target != VoiceState.LISTENING:
                self._listen_gen += 1
                self._listen_deadline = None
                followup_to_cancel = self._followup_task
                self._followup_task = None

        self._safe_stop_audio_and_tts()
        _cancel_task(followup_to_cancel)

        if target == VoiceState.LISTENING:
            if not self._enter_listening_window(source="hotkey"):
                return False
        else:
            self._set_state(target, skip_if_current={VoiceState.STOPPED})
        if target != VoiceState.AWAITING_CONFIRMATION:
            self._emit_interrupt()
        return True

    async def speak_stream(self, text_iter: AsyncIterator[str] | Iterable[str]) -> None:
        """Stream LLM text deltas into SentenceBuffer -> TTS -> AudioIO with barge-in support."""
        with self._lock:
            if not self._enabled:
                return
            self._loop = asyncio.get_running_loop()
            self._speak_generation += 1
            gen = self._speak_generation
            self._speaking_confirmation = False
            self._listen_gen += 1
            self._listen_deadline = None
            followup = self._followup_task
            self._followup_task = None
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()

        _cancel_task(followup)

        self._set_state(VoiceState.SPEAKING, skip_if_current={VoiceState.STOPPED})
        sentence_buf = SentenceBuffer()

        try:
            async for delta in _iter_chunks(text_iter):
                if not self._is_speak_active(gen):
                    return
                for sentence in sentence_buf.feed(delta):
                    if not await self._synthesize_and_play(sentence, gen):
                        return

            remainder = sentence_buf.flush()
            if remainder and self._is_speak_active(gen):
                if not await self._synthesize_and_play(remainder, gen):
                    return

            # Wait for scheduled PCM buffers to finish playing unless interrupted.
            while self._is_speak_active(gen) and self.audio_io.is_playing():
                await asyncio.sleep(_PLAYBACK_POLL_SECONDS)
        except asyncio.CancelledError:
            if self._is_speak_active(gen):
                raise
            return

        if self._is_speak_active(gen):
            self._enter_listening_window(source="followup")

    async def enter_confirmation(
        self,
        request_id: str,
        prompt: str,
        *,
        destructive: bool = False,
        can_approve: bool = True,
    ) -> None:
        """Speak a confirmation prompt (if TTS available) and await a strict voice decision.

        Without `can_approve`, voice can only refuse, because the details have to be read.
        """
        with self._lock:
            if not self._enabled:
                return
            self._loop = asyncio.get_running_loop()
            self._confirm_request_id = request_id
            self._confirm_destructive = bool(destructive)
            self._confirm_can_approve = can_approve
            self._confirm_reprompt_count = 0
            self._last_confirm_reprompt_at = float("-inf")
            self._speak_generation += 1
            gen = self._speak_generation
            self._speaking_confirmation = True
            self._listen_gen += 1
            self._listen_deadline = None
            followup = self._followup_task
            self._followup_task = None
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()

        self._safe_stop_audio_and_tts()
        _cancel_task(followup)

        await self._speak_confirmation_prompt(request_id, prompt, gen)

    async def _speak_confirmation_prompt(self, request_id: str, prompt: str, gen: int) -> None:
        cleaned_prompt = prompt.strip()
        if cleaned_prompt and self.tts is not None:
            self._set_state(VoiceState.SPEAKING, skip_if_current={VoiceState.STOPPED})
            try:
                completed = await self._synthesize_and_play(cleaned_prompt, gen)
                while (
                    completed
                    and self._is_confirm_speak_active(gen, request_id)
                    and self.audio_io.is_playing()
                ):
                    await asyncio.sleep(_PLAYBACK_POLL_SECONDS)
            except asyncio.CancelledError:
                if self._is_confirm_speak_active(gen, request_id):
                    raise
                return

        with self._lock:
            still_waiting = (
                self._enabled
                and self._confirm_request_id == request_id
                and gen == self._speak_generation
            )
            if still_waiting:
                self._speaking_confirmation = False
                self._segmenter.reset()
        if still_waiting:
            self._set_state(VoiceState.AWAITING_CONFIRMATION, skip_if_current={VoiceState.STOPPED})

    def exit_confirmation(self, next_state: VoiceState = VoiceState.IDLE) -> None:
        """Clear pending confirmation state and return to next_state if still enabled."""
        stop_prompt = False
        should_transition = False
        with self._lock:
            self._confirm_request_id = None
            self._confirm_destructive = False
            self._confirm_reprompt_count = 0
            self._last_confirm_reprompt_at = float("-inf")
            self._barge_in_speech_ms = 0.0
            self._barge_in_buffer.clear()
            self._segmenter.reset()
            if self._speaking_confirmation:
                self._speak_generation += 1
                self._speaking_confirmation = False
                stop_prompt = True
            if self._state in {VoiceState.AWAITING_CONFIRMATION, VoiceState.SPEAKING} and (
                self._state == VoiceState.AWAITING_CONFIRMATION or stop_prompt
            ):
                should_transition = True

        if stop_prompt:
            self._safe_stop_audio_and_tts()
        if should_transition:
            self._set_state(next_state, skip_if_current={VoiceState.STOPPED})

    def handle_audio_frame(self, pcm_f32: np.ndarray, rms: float | None = None) -> None:
        """Process one incoming 16 kHz PCM capture frame from the audio thread or tests."""
        frame = to_mono_f32(pcm_f32)
        if frame.size == 0:
            return

        level = compute_rms(frame) if rms is None else float(rms)
        frame_ms = (frame.size / float(CAPTURE_SAMPLE_RATE)) * 1000.0
        now = self._clock()

        emit_level = False
        utterance: np.ndarray | None = None
        utterance_mode: str | None = None
        confirm_req_id: str | None = None
        confirm_destructive = False
        expired_to_idle = False
        followup_to_cancel: asyncio.Task[None] | None = None
        trigger_barge_in = False
        replayed_frames: list[tuple[np.ndarray, float]] = []

        with self._lock:
            if not self._enabled or self._state == VoiceState.STOPPED:
                return

            noise_threshold = self._noise_floor.update(level, frame_ms)
            loud = level >= max(self.vad_threshold, noise_threshold)
            is_speech, barge_in_ms = self._judge_speech(frame, loud)

            state = self._state
            if now - self._last_level_emit >= self._level_interval:
                self._last_level_emit = now
                emit_level = True

            if state == VoiceState.SPEAKING:
                if not self.audio_io.aec_active:
                    self._barge_in_speech_ms = 0.0
                    self._barge_in_buffer.clear()
                elif loud and is_speech:
                    self._barge_in_speech_ms += frame_ms
                    self._barge_in_buffer.append((frame, level))
                    if self._barge_in_speech_ms >= barge_in_ms:
                        replayed_frames = list(self._barge_in_buffer)
                        self._barge_in_speech_ms = 0.0
                        self._barge_in_buffer.clear()
                        trigger_barge_in = True
                else:
                    self._barge_in_speech_ms = 0.0
                    self._barge_in_buffer.clear()
            elif state == VoiceState.THINKING:
                self._segmenter.reset()
            elif state == VoiceState.IDLE:
                utterance = self._segmenter.push(frame, rms=level, is_speech=is_speech)
                if utterance is not None:
                    utterance_mode = "wake"
            elif state == VoiceState.LISTENING:
                if (
                    self._listen_deadline is not None
                    and now >= self._listen_deadline
                    and not self._segmenter._in_speech
                    and not is_speech
                ):
                    self._listen_deadline = None
                    self._listen_gen += 1
                    self._segmenter.reset()
                    followup_to_cancel = self._followup_task
                    self._followup_task = None
                    expired_to_idle = True
                else:
                    utterance = self._segmenter.push(frame, rms=level, is_speech=is_speech)
                    if utterance is not None:
                        utterance_mode = self._listen_source
            elif state == VoiceState.AWAITING_CONFIRMATION:
                utterance = self._segmenter.push(frame, rms=level, is_speech=is_speech)
                if utterance is not None:
                    utterance_mode = "confirmation"
                    confirm_req_id = self._confirm_request_id
                    confirm_destructive = self._confirm_destructive

        if emit_level:
            self._emit_event("audio_level", {"level": level, "state": state.value})

        if trigger_barge_in:
            if self.interrupt(VoiceState.LISTENING):
                with self._lock:
                    if self._enabled and self._state != VoiceState.STOPPED:
                        replay_mode = (
                            "confirmation"
                            if self._state == VoiceState.AWAITING_CONFIRMATION
                            else self._listen_source
                        )
                        replay_req_id = self._confirm_request_id
                        replay_destructive = self._confirm_destructive
                        for buffered_frame, buffered_level in replayed_frames:
                            maybe_utt = self._segmenter.push(
                                buffered_frame,
                                rms=buffered_level,
                                is_speech=True,
                            )
                            if maybe_utt is not None:
                                utterance = maybe_utt
                                utterance_mode = replay_mode
                                confirm_req_id = replay_req_id
                                confirm_destructive = replay_destructive
                                break
        elif expired_to_idle:
            _cancel_task(followup_to_cancel)
            self._set_state(VoiceState.IDLE, skip_if_current={VoiceState.STOPPED})

        if utterance is not None and utterance_mode is not None:
            self._schedule_utterance(
                utterance,
                mode=utterance_mode,
                confirm_request_id=confirm_req_id,
                confirm_destructive=confirm_destructive,
            )

    def _enter_listening_window(
        self,
        *,
        source: str,
        allow_from_stopped: bool = False,
        preserve_speech: bool = False,
    ) -> bool:
        deadline = self._clock() + max(0.0, float(self.settings.voice.followup_seconds))
        old_task: asyncio.Task[None] | None = None
        with self._lock:
            if not self._enabled or (
                not allow_from_stopped and self._state == VoiceState.STOPPED
            ):
                return False
            self._listen_gen += 1
            gen = self._listen_gen
            self._listen_deadline = deadline
            self._listen_source = source
            if not (preserve_speech and self._segmenter._in_speech):
                self._segmenter.reset()
            old_task = self._followup_task
            self._followup_task = None
            loop = self._loop

        _cancel_task(old_task)

        skip = None if allow_from_stopped else {VoiceState.STOPPED}
        self._set_state(VoiceState.LISTENING, skip_if_current=skip)

        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

        if loop is not None and not loop.is_closed():
            timeout_s = max(0.0, float(self.settings.voice.followup_seconds))

            def _spawn() -> None:
                with self._lock:
                    if (
                        not self._enabled
                        or gen != self._listen_gen
                        or self._state != VoiceState.LISTENING
                    ):
                        return
                    self._followup_task = loop.create_task(
                        self._watch_followup_timeout(gen, timeout_s)
                    )

            if _is_on_loop(loop):
                _spawn()
            else:
                try:
                    loop.call_soon_threadsafe(_spawn)
                except RuntimeError:
                    pass
        return True

    async def _watch_followup_timeout(self, listen_gen: int, timeout_s: float) -> None:
        try:
            await asyncio.sleep(timeout_s)
        except asyncio.CancelledError:
            return

        should_expire = False
        with self._lock:
            if (
                listen_gen == self._listen_gen
                and self._state == VoiceState.LISTENING
                and not self._segmenter._in_speech
            ):
                self._listen_deadline = None
                self._segmenter.reset()
                self._followup_task = None
                should_expire = True
        if should_expire:
            self._set_state(VoiceState.IDLE)

    async def _synthesize_and_play(self, text: str, gen: int) -> bool:
        if not text.strip():
            return self._is_speak_active(gen)
        if self.tts is None:
            return self._is_speak_active(gen)

        try:
            pcm, sample_rate = await asyncio.to_thread(self.tts.synthesize, text)
        except Exception as exc:
            if not self._is_speak_active(gen):
                return False
            logger.exception("TTS synthesis failed")
            self._emit_event("error", {"source": "tts", "message": str(exc)})
            return False

        if not self._is_speak_active(gen):
            return False

        if pcm.size > 0:
            try:
                self.audio_io.play_pcm(pcm, sample_rate)
            except Exception as exc:
                if not self._is_speak_active(gen):
                    return False
                logger.exception("Audio playback failed")
                self._emit_event("error", {"source": "audio_io", "message": str(exc)})
                return False
        return True

    def _is_speak_active(self, gen: int) -> bool:
        with self._lock:
            return (
                self._enabled
                and gen == self._speak_generation
                and self._state == VoiceState.SPEAKING
            )

    def _is_confirm_speak_active(self, gen: int, request_id: str) -> bool:
        with self._lock:
            return (
                self._enabled
                and gen == self._speak_generation
                and self._confirm_request_id == request_id
                and self._state == VoiceState.SPEAKING
            )

    def _safe_stop_audio_and_tts(self) -> None:
        try:
            self.audio_io.stop_playback()
        except Exception:
            logger.debug("Ignoring stop_playback error", exc_info=True)
        if self.tts is not None:
            try:
                self.tts.stop()
            except Exception:
                logger.debug("Ignoring tts.stop error", exc_info=True)

    def _set_state(
        self,
        new_state: VoiceState,
        *,
        skip_if_current: set[VoiceState] | None = None,
    ) -> None:
        with self._lock:
            previous = self._state
            if previous == new_state:
                return
            if skip_if_current and previous in skip_if_current:
                return
            self._state = new_state
        self._emit_event(
            "state_changed",
            {"state": new_state.value, "previous": previous.value},
        )

    def _schedule_utterance(
        self,
        utterance: np.ndarray,
        *,
        mode: str,
        confirm_request_id: str | None,
        confirm_destructive: bool,
    ) -> None:
        if self.stt is None:
            return

        loop = self._resolve_loop()
        if loop is None or loop.is_closed():
            logger.debug("No running event loop available to transcribe utterance")
            return

        def _spawn() -> None:
            task = loop.create_task(
                self._process_utterance(
                    utterance,
                    mode=mode,
                    confirm_request_id=confirm_request_id,
                    confirm_destructive=confirm_destructive,
                )
            )
            with self._lock:
                self._bg_tasks.add(task)
            task.add_done_callback(self._discard_bg_task)

        if _is_on_loop(loop):
            _spawn()
        else:
            loop.call_soon_threadsafe(_spawn)

    def _discard_bg_task(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            self._bg_tasks.discard(task)

    async def _process_utterance(
        self,
        utterance: np.ndarray,
        *,
        mode: str,
        confirm_request_id: str | None,
        confirm_destructive: bool,
    ) -> None:
        if self.stt is None or not self.enabled:
            return

        try:
            transcript = await asyncio.to_thread(
                self.stt.transcribe, utterance, CAPTURE_SAMPLE_RATE
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("STT transcription failed")
            self._emit_event("error", {"source": "stt", "message": str(exc)})
            return

        text = (transcript or "").strip()
        if not text or not self.enabled:
            return

        if mode == "confirmation":
            with self._lock:
                if (
                    self._state != VoiceState.AWAITING_CONFIRMATION
                    or confirm_request_id is None
                    or self._confirm_request_id != confirm_request_id
                ):
                    return
            self._emit_event(
                "transcript",
                {"text": text, "command_text": text, "source": "confirmation"},
            )
            decision = parse_voice_confirmation(text, destructive=confirm_destructive)
            with self._lock:
                can_approve = self._confirm_can_approve
            if decision is None or (decision and not can_approve):
                await self._maybe_reprompt_confirmation(
                    confirm_request_id, text, destructive=confirm_destructive
                )
                return
            await self._invoke_async(
                self.on_confirm_decision, confirm_request_id, decision, "voice"
            )
            with self._lock:
                still_same = self._confirm_request_id == confirm_request_id
            if still_same:
                self.exit_confirmation(VoiceState.IDLE)
            return

        if mode == "wake":
            with self._lock:
                state = self._state
                listen_source = self._listen_source
            if state == VoiceState.LISTENING and listen_source == "wake_followup":
                # Promoted from an in-flight wake-mode utterance after wake word activated LISTENING.
                mode = "wake_followup"
            elif state != VoiceState.IDLE:
                return
            else:
                match = self.wake_matcher.match(text)
                if not match.matched:
                    return
                self._emit_event(
                    "transcript",
                    {
                        "text": match.raw_text,
                        "command_text": match.command_text,
                        "source": "wake",
                    },
                )
                if not match.command_text:
                    self._enter_listening_window(source="wake_followup", preserve_speech=True)
                    return
                command = match.command_text

        if mode != "wake":
            with self._lock:
                if self._state not in {VoiceState.LISTENING, VoiceState.IDLE}:
                    return
                self._listen_deadline = None
                self._listen_gen += 1
                followup = self._followup_task
                self._followup_task = None
            _cancel_task(followup)

            wake = self.wake_matcher.match(text)
            if wake.matched and not wake.command_text:
                self._enter_listening_window(source=mode, preserve_speech=True)
                return
            command = wake.command_text if wake.matched else text
            self._emit_event(
                "transcript",
                {"text": text, "command_text": command, "source": mode},
            )

        with self._lock:
            self._utterance_gen += 1
            utt_gen = self._utterance_gen
        self._set_state(VoiceState.THINKING)
        try:
            await self._invoke_async(self.on_utterance, command)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Error inside on_utterance callback")
            self._emit_event("error", {"source": "utterance", "message": str(exc)})
        finally:
            should_reset = False
            with self._lock:
                if self._utterance_gen == utt_gen and self._state == VoiceState.THINKING:
                    should_reset = True
            if should_reset:
                self._set_state(VoiceState.IDLE)

    async def _maybe_reprompt_confirmation(
        self,
        request_id: str,
        transcript: str,
        *,
        destructive: bool,
    ) -> None:
        now = self._clock()
        gen: int | None = None
        prompt = _DESTRUCTIVE_CONFIRM_REPROMPT_TEXT if destructive else _CONFIRM_REPROMPT_TEXT

        with self._lock:
            if not self._confirm_can_approve:
                prompt = _REVIEW_REPROMPT_TEXT
            if (
                not self._enabled
                or self._state != VoiceState.AWAITING_CONFIRMATION
                or self._confirm_request_id != request_id
            ):
                return
            if self._confirm_reprompt_count >= _MAX_CONFIRM_REPROMPTS:
                return
            if (
                self._confirm_reprompt_count > 0
                and now - self._last_confirm_reprompt_at < _CONFIRM_REPROMPT_COOLDOWN_S
            ):
                return
            self._confirm_reprompt_count += 1
            self._last_confirm_reprompt_at = now
            if self.tts is not None:
                self._speak_generation += 1
                gen = self._speak_generation
                self._speaking_confirmation = True
                self._barge_in_speech_ms = 0.0
                self._barge_in_buffer.clear()
                self._segmenter.reset()

        self._emit_event(
            "confirm_reprompt",
            {
                "request_id": request_id,
                "text": transcript,
                "destructive": destructive,
                "prompt": prompt,
            },
        )
        if gen is not None:
            await self._speak_confirmation_prompt(request_id, prompt, gen)

    def _emit_interrupt(self) -> None:
        cb = self.on_interrupt
        if cb is None:
            return
        try:
            result = cb()
        except Exception:
            logger.exception("Error inside voice interrupt callback")
            return
        if not inspect.isawaitable(result):
            return
        loop = self._resolve_loop()
        if loop is None or loop.is_closed():
            if inspect.iscoroutine(result):
                result.close()
            return
        if _is_on_loop(loop):
            loop.create_task(_await_safe(result))
        else:
            asyncio.run_coroutine_threadsafe(_await_safe(result), loop)

    def _resolve_loop(self) -> asyncio.AbstractEventLoop | None:
        with self._lock:
            loop = self._loop
        if loop is not None:
            return loop
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        cb = self.on_event
        if cb is None:
            return
        try:
            result = cb(event_type, payload)
        except Exception:
            logger.exception("Error inside voice event callback (%s)", event_type)
            return
        if not inspect.isawaitable(result):
            return

        loop = self._resolve_loop()
        if loop is None or loop.is_closed():
            if inspect.iscoroutine(result):
                result.close()
            return
        if _is_on_loop(loop):
            loop.create_task(_await_safe(result))
        else:
            asyncio.run_coroutine_threadsafe(_await_safe(result), loop)

    async def _invoke_async(self, cb: Callable[..., Any] | None, *args: Any) -> None:
        if cb is None:
            return
        result = cb(*args)
        if inspect.isawaitable(result):
            await result


def _is_on_loop(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel an asyncio.Task safely from either its event loop thread or another thread."""
    if task is None or task.done():
        return
    try:
        loop = task.get_loop()
    except RuntimeError:
        return
    if loop.is_closed():
        return
    if _is_on_loop(loop):
        task.cancel()
    else:
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            return


async def _await_safe(awaitable: Awaitable[Any]) -> None:
    try:
        await awaitable
    except Exception:
        logger.exception("Error awaiting voice callback")
