"""Tests for fuzzy wake word matching, voice confirmation parsing, and voice pipeline."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import numpy as np
import pytest

from alfred.config import Settings
from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE
from alfred.voice.pipeline import VoicePipeline, VoiceState
from alfred.voice.stt import NoiseFloor
from alfred.voice.wake import WakeMatch, WakeWordMatcher, parse_voice_confirmation


class _FakeAudioIO:
    """In-memory AudioIO test double."""

    def __init__(self, *, aec_active: bool = True) -> None:
        self.aec_active = aec_active
        self.on_frame: Any = None
        self.capture_started = False
        self.played: list[tuple[np.ndarray, int]] = []
        self.stop_playback_calls = 0
        self.playing = False

    def start_capture(self, on_frame: Any) -> None:
        self.on_frame = on_frame
        self.capture_started = True

    def stop_capture(self) -> None:
        self.capture_started = False
        self.on_frame = None

    def play_pcm(self, pcm_f32: np.ndarray, sample_rate: int) -> None:
        self.played.append((pcm_f32.copy(), sample_rate))

    def stop_playback(self) -> None:
        self.stop_playback_calls += 1
        self.playing = False

    def is_playing(self) -> bool:
        return self.playing


class _FakeSTT:
    """Deterministic STT stub returning queued transcripts."""

    def __init__(self, transcripts: list[str]) -> None:
        self._transcripts = list(transcripts)
        self.calls: list[tuple[int, int]] = []

    def transcribe(self, pcm_f32: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> str:
        self.calls.append((int(pcm_f32.size), sample_rate))
        return self._transcripts.pop(0) if self._transcripts else ""


class _FakeTTS:
    """Deterministic TTS stub with optional blocking/cancellation support."""

    def __init__(self, *, fail_on_stop: bool = False) -> None:
        self.synthesized: list[str] = []
        self.stop_calls = 0
        self.fail_on_stop = fail_on_stop
        self._cancel_event = threading.Event()
        self.started_event = threading.Event()

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        self.synthesized.append(text)
        if self.fail_on_stop:
            self._cancel_event.clear()
            self.started_event.set()
            cancelled = self._cancel_event.wait(timeout=2.0)
            if cancelled:
                raise RuntimeError("macOS say exited with code -15: terminated")
        return np.full(220, 0.25, dtype=np.float32), 22050

    def stop(self) -> None:
        self.stop_calls += 1
        self._cancel_event.set()


def _make_frame(duration_ms: float, amplitude: float) -> np.ndarray:
    samples = int(round(CAPTURE_SAMPLE_RATE * duration_ms / 1000.0))
    return np.full(samples, amplitude, dtype=np.float32)


def test_fuzzy_wake_word_matches_variants_and_extracts_command() -> None:
    matcher = WakeWordMatcher(wake_word="alfred", aliases=["alfrad", "alfredo"], max_distance=2)

    m1 = matcher.match("Hey Alfred, set volume to 50")
    assert m1 == WakeMatch(
        matched=True,
        command_text="set volume to 50",
        raw_text="Hey Alfred, set volume to 50",
    )

    m2 = matcher.match("Alfrad what time is it")
    assert m2 == WakeMatch(
        matched=True,
        command_text="what time is it",
        raw_text="Alfrad what time is it",
    )

    m3 = matcher.match("Hey, alfredo: open Safari")
    assert m3.matched is True
    assert m3.command_text == "open Safari"

    m4 = matcher.match("Alferd")
    assert m4.matched is True
    assert m4.command_text == ""

    m5 = matcher.match("Hey, al fred, check notes")
    assert m5.matched is True
    assert m5.command_text == "check notes"

    assert matcher.match("What is the weather today").matched is False
    assert matcher.match("Hey what time is it").matched is False
    assert matcher.match("A red car drove past").matched is False
    assert matcher.match("   ").matched is False


def test_voice_confirmation_parser_rejects_ambiguous_utterances() -> None:
    assert parse_voice_confirmation("yes, allow") is True
    assert parse_voice_confirmation("no, cancel") is False
    assert parse_voice_confirmation("maybe later") is None
    assert parse_voice_confirmation("hmm okay") is None
    assert parse_voice_confirmation("yeah", destructive=False) is True
    assert parse_voice_confirmation("yeah", destructive=True) is None
    assert parse_voice_confirmation("yes", destructive=True) is None
    assert parse_voice_confirmation("yes confirm", destructive=True) is True
    assert parse_voice_confirmation("no, cancel", destructive=True) is False
    assert parse_voice_confirmation("yes, wait, no") is None
    assert parse_voice_confirmation("") is None


async def test_wake_word_heard_over_noise_louder_than_the_fixed_threshold() -> None:
    # macOS voice processing can amplify a quiet room to about 0.02 RMS.
    noise, speech = 0.02, 0.1
    heard: list[str] = []
    pipeline = VoicePipeline(
        Settings(),
        _FakeAudioIO(),
        stt=_FakeSTT(["", "Alfred, what time is it?"]),  # type: ignore[arg-type]
        on_utterance=heard.append,
    )
    await pipeline.start()
    assert noise > pipeline.vad_threshold

    for amplitude, frames in ((noise, 100), (speech, 40), (noise, 60)):
        for _ in range(frames):
            pipeline.handle_audio_frame(_make_frame(20, amplitude))
        await asyncio.sleep(0.05)
    assert heard == ["what time is it?"]

    # The same noise must not interrupt Alfred while speaking, but speech still does.
    pipeline._set_state(VoiceState.SPEAKING)
    for _ in range(50):
        pipeline.handle_audio_frame(_make_frame(20, noise))
    assert pipeline.state == VoiceState.SPEAKING
    for _ in range(15):
        pipeline.handle_audio_frame(_make_frame(20, speech))
    assert pipeline.state == VoiceState.LISTENING
    await pipeline.stop()


def test_noise_floor_keeps_quiet_rooms_sensitive_and_never_blocks_loud_speech() -> None:
    quiet = NoiseFloor()
    assert [quiet.update(0.0005, 20) for _ in range(200)][-1] < 0.015
    assert NoiseFloor().update(0.02, 20) == 0.0  # not enough history yet
    loud = NoiseFloor()
    assert [loud.update(0.3, 20) for _ in range(500)][-1] == NoiseFloor.MAX_THRESHOLD


def test_barge_in_ignores_short_noise_and_interrupts_on_sustained_speech() -> None:
    settings = Settings()
    settings.voice.barge_in_min_speech_ms = 200
    audio = _FakeAudioIO(aec_active=True)
    pipeline = VoicePipeline(settings, audio, stt=None, tts=None)

    # Enter SPEAKING state directly for synchronous frame-level barge-in test.
    pipeline._set_state(VoiceState.SPEAKING)

    # 100ms loud noise does NOT interrupt.
    pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
    assert audio.stop_playback_calls == 0
    assert pipeline.state == VoiceState.SPEAKING

    # Quiet frame resets accumulated speech duration.
    pipeline.handle_audio_frame(_make_frame(50, 0.001), rms=0.001)
    assert audio.stop_playback_calls == 0
    assert pipeline.state == VoiceState.SPEAKING

    # Another isolated 100ms burst still does NOT interrupt.
    pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
    assert audio.stop_playback_calls == 0
    assert pipeline.state == VoiceState.SPEAKING

    # Next consecutive 100ms loud frame crosses 200ms sustained speech -> interrupts!
    pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
    assert audio.stop_playback_calls == 1
    assert pipeline.state == VoiceState.LISTENING

    # Without hardware AEC, loud audio must NOT trigger barge-in.
    audio_no_aec = _FakeAudioIO(aec_active=False)
    pipeline_no_aec = VoicePipeline(settings, audio_no_aec, stt=None, tts=None)
    pipeline_no_aec._set_state(VoiceState.SPEAKING)
    for _ in range(4):
        pipeline_no_aec.handle_audio_frame(_make_frame(100, 0.2), rms=0.2)
    assert audio_no_aec.stop_playback_calls == 0
    assert pipeline_no_aec.state == VoiceState.SPEAKING


async def test_pipeline_followup_window_trigger_listen_and_interrupt_tts() -> None:
    settings = Settings()
    settings.voice.followup_seconds = 0.08
    audio = _FakeAudioIO(aec_active=True)
    tts = _FakeTTS()
    events: list[tuple[str, dict[str, Any]]] = []

    async def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    pipeline = VoicePipeline(settings, audio, stt=None, tts=tts, on_event=_on_event)
    await pipeline.start()
    try:
        assert pipeline.state == VoiceState.IDLE

        async def _deltas():
            yield "Hello there. "
            yield "How can I help?"

        await pipeline.speak_stream(_deltas())
        assert tts.synthesized == ["Hello there.", "How can I help?"]
        assert len(audio.played) == 2
        assert pipeline.state == VoiceState.LISTENING

        # Follow-up window expires back to IDLE.
        await asyncio.sleep(0.18)
        assert pipeline.state == VoiceState.IDLE

        # trigger_listen toggles IDLE -> LISTENING.
        pipeline.trigger_listen()
        assert pipeline.state == VoiceState.LISTENING

        # Rapid frames throttle audio_level events to ~30fps.
        level_events_before = sum(1 for e, _ in events if e == "audio_level")
        now = time.monotonic()
        for _ in range(10):
            pipeline.handle_audio_frame(_make_frame(10, 0.001), rms=0.001)
        await asyncio.sleep(0)
        elapsed = time.monotonic() - now
        level_events_after = sum(1 for e, _ in events if e == "audio_level")
        assert (level_events_after - level_events_before) <= max(2, int(elapsed * 30) + 2)

        # Cancelling TTS synthesis mid-flight via interrupt() finishes cleanly without raising.
        cancelling_tts = _FakeTTS(fail_on_stop=True)
        pipeline2 = VoicePipeline(settings, audio, stt=None, tts=cancelling_tts)
        await pipeline2.start()
        try:
            async def _one_sentence():
                yield "Long sentence being interrupted."

            task = asyncio.create_task(pipeline2.speak_stream(_one_sentence()))
            while not cancelling_tts.started_event.is_set():
                await asyncio.sleep(0.005)
            pipeline2.trigger_listen()
            await task
            assert cancelling_tts.stop_calls == 1
            assert pipeline2.state == VoiceState.LISTENING
        finally:
            await pipeline2.stop()
    finally:
        await pipeline.stop()
    assert pipeline.state == VoiceState.STOPPED


async def test_pipeline_confirmation_voice_flow_and_wake_utterance() -> None:
    settings = Settings()
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(["yeah", "yes confirm", "Hey Alfred, check calendar"])
    decisions: list[tuple[str, bool, str]] = []
    utterances: list[str] = []

    async def _on_confirm(request_id: str, approved: bool, source: str) -> None:
        decisions.append((request_id, approved, source))

    def _on_utterance(text: str) -> None:
        utterances.append(text)

    pipeline = VoicePipeline(
        settings,
        audio,
        stt=stt,
        tts=None,
        on_utterance=_on_utterance,
        on_confirm_decision=_on_confirm,
    )
    await pipeline.start()
    try:
        # Enter destructive confirmation (tts=None -> immediately AWAITING_CONFIRMATION).
        await pipeline.enter_confirmation("req-1", "Delete file?", destructive=True)
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION

        # First utterance "yeah" is ambiguous for destructive -> ignored, stays AWAITING_CONFIRMATION.
        for _ in range(10):
            pipeline.handle_audio_frame(_make_frame(20, 0.1), rms=0.1)
        for _ in range(40):
            pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)
        await asyncio.sleep(0.05)
        assert decisions == []
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION

        # Second utterance "yes confirm" -> resolves approved=True via "voice" and exits to IDLE.
        for _ in range(10):
            pipeline.handle_audio_frame(_make_frame(20, 0.1), rms=0.1)
        for _ in range(40):
            pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)
        await asyncio.sleep(0.05)
        assert decisions == [("req-1", True, "voice")]
        assert pipeline.state == VoiceState.IDLE

        # Third utterance in IDLE matches fuzzy wake word and calls on_utterance.
        for _ in range(10):
            pipeline.handle_audio_frame(_make_frame(20, 0.1), rms=0.1)
        for _ in range(40):
            pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)
        await asyncio.sleep(0.05)
        assert utterances == ["check calendar"]
        assert pipeline.state == VoiceState.IDLE
    finally:
        await pipeline.stop()


def _feed_utterance(pipeline: VoicePipeline) -> None:
    for _ in range(10):
        pipeline.handle_audio_frame(_make_frame(20, 0.1), rms=0.1)
    for _ in range(40):
        pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)


async def test_ambiguous_confirmation_reprompts_with_cooldown_and_cap() -> None:
    settings = Settings()
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(["maybe", "hmm", "still unsure", "not sure again", "yes confirm"])
    tts = _FakeTTS()
    events: list[tuple[str, dict[str, Any]]] = []
    decisions: list[tuple[str, bool, str]] = []
    now = [100.0]

    def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    def _on_confirm(request_id: str, approved: bool, source: str) -> None:
        decisions.append((request_id, approved, source))

    pipeline = VoicePipeline(
        settings,
        audio,
        stt=stt,
        tts=tts,
        on_event=_on_event,
        on_confirm_decision=_on_confirm,
        clock=lambda: now[0],
    )
    await pipeline.start()
    try:
        await pipeline.enter_confirmation("req-d", "Delete notes?", destructive=True)
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        assert len(tts.synthesized) == 1

        # 1st ambiguous utterance -> re-prompts via event + TTS.
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        reprompts = [p for e, p in events if e == "confirm_reprompt"]
        assert len(reprompts) == 1
        assert "yes confirm" in reprompts[0]["prompt"].lower()
        assert len(tts.synthesized) == 2
        assert decisions == []
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION

        # 2nd ambiguous utterance within cooldown -> throttled (no extra TTS/event).
        now[0] += 0.5
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert sum(1 for e, _ in events if e == "confirm_reprompt") == 1
        assert len(tts.synthesized) == 2

        # 3rd ambiguous utterance after cooldown -> 2nd (final) re-prompt.
        now[0] += 3.0
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert sum(1 for e, _ in events if e == "confirm_reprompt") == 2
        assert len(tts.synthesized) == 3

        # 4th ambiguous utterance even after cooldown -> capped at 2 re-prompts.
        now[0] += 10.0
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert sum(1 for e, _ in events if e == "confirm_reprompt") == 2
        assert len(tts.synthesized) == 3

        # Clear destructive confirmation resolves cleanly.
        _feed_utterance(pipeline)
        await asyncio.sleep(0.05)
        assert decisions == [("req-d", True, "voice")]
        assert pipeline.state == VoiceState.IDLE
    finally:
        await pipeline.stop()


async def test_enter_confirmation_barge_in_preserves_buffered_speech() -> None:
    settings = Settings()
    settings.voice.barge_in_min_speech_ms = 200
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(["yes confirm"])
    tts = _FakeTTS(fail_on_stop=True)
    decisions: list[tuple[str, bool, str]] = []
    interrupt_calls = 0

    def _on_interrupt() -> None:
        nonlocal interrupt_calls
        interrupt_calls += 1

    pipeline = VoicePipeline(
        settings,
        audio,
        stt=stt,
        tts=tts,
        on_confirm_decision=lambda req_id, ok, src: decisions.append((req_id, ok, src)),
        on_interrupt=_on_interrupt,
    )
    await pipeline.start()
    try:
        confirm_task = asyncio.create_task(
            pipeline.enter_confirmation("req-b", "Delete file?", destructive=True)
        )
        while not tts.started_event.is_set():
            await asyncio.sleep(0.005)
        assert pipeline.state == VoiceState.SPEAKING

        # Barge in with 200ms sustained speech while the confirmation prompt is speaking.
        pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
        pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        assert pipeline._segmenter._in_speech is True
        # Must NOT emit turn interrupt when barging in during a confirmation prompt.
        assert interrupt_calls == 0

        # Let enter_confirmation unwind; it must NOT reset _segmenter and drop barge-in frames.
        await confirm_task
        assert pipeline.state == VoiceState.AWAITING_CONFIRMATION
        assert pipeline._segmenter._in_speech is True

        # Trailing silence finishes the utterance and passes full buffered speech to STT.
        for _ in range(40):
            pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)
        await asyncio.sleep(0.05)
        assert len(stt.calls) == 1
        assert stt.calls[0][0] >= int(CAPTURE_SAMPLE_RATE * 0.2)
        assert decisions == [("req-b", True, "voice")]
    finally:
        await pipeline.stop()


async def test_cross_thread_followup_cancellation_uses_call_soon_threadsafe() -> None:
    settings = Settings()
    settings.voice.followup_seconds = 10.0
    audio = _FakeAudioIO(aec_active=True)
    loop = asyncio.get_running_loop()
    now = [10.0]
    call_soon_calls: list[Any] = []
    orig_call_soon_threadsafe = loop.call_soon_threadsafe

    def _spy(callback: Any, *args: Any, **kwargs: Any) -> Any:
        call_soon_calls.append(callback)
        return orig_call_soon_threadsafe(callback, *args, **kwargs)

    loop.call_soon_threadsafe = _spy  # type: ignore[method-assign]
    pipeline = VoicePipeline(settings, audio, stt=None, tts=None, clock=lambda: now[0])
    try:
        await pipeline.start()
        pipeline.trigger_listen()
        await asyncio.sleep(0)
        task1 = pipeline._followup_task
        assert task1 is not None and not task1.done()

        errors: list[BaseException] = []

        def _expire_from_worker() -> None:
            try:
                now[0] = 25.0
                pipeline.handle_audio_frame(_make_frame(20, 0.001), rms=0.001)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=_expire_from_worker)
        t1.start()
        t1.join(timeout=2.0)
        await asyncio.sleep(0.02)
        assert errors == []
        # _watch_followup_timeout catches CancelledError and returns, so done() completes early
        # (well before the 10s timeout) and proves call_soon_threadsafe(task.cancel) fired.
        assert task1.done()
        assert pipeline.state == VoiceState.IDLE
        assert any(cb == task1.cancel for cb in call_soon_calls)

        # Also verify cross-thread set_enabled(False) cancels _followup_task safely.
        pipeline.trigger_listen()
        await asyncio.sleep(0)
        task2 = pipeline._followup_task
        assert task2 is not None and not task2.done()

        t2 = threading.Thread(target=lambda: pipeline.set_enabled(False))
        t2.start()
        t2.join(timeout=2.0)
        await asyncio.sleep(0.02)
        assert task2.done()
        assert pipeline.state == VoiceState.STOPPED
        assert any(cb == task2.cancel for cb in call_soon_calls)
    finally:
        loop.call_soon_threadsafe = orig_call_soon_threadsafe  # type: ignore[method-assign]
        await pipeline.stop()


async def test_interrupt_does_not_resurrect_stopped_or_disabled_pipeline() -> None:
    settings = Settings()
    settings.voice.barge_in_min_speech_ms = 200
    audio = _FakeAudioIO(aec_active=True)

    pipeline_ref: dict[str, VoicePipeline] = {}

    def _disable_on_level(event_type: str, _payload: dict[str, Any]) -> None:
        if event_type == "audio_level":
            p = pipeline_ref["p"]
            if p._state == VoiceState.SPEAKING and p._barge_in_speech_ms == 0.0:
                p.set_enabled(False)

    # First check direct interrupt() while STOPPED / disabled returns False.
    pipeline = VoicePipeline(settings, audio, stt=None, tts=None)
    assert pipeline.interrupt(VoiceState.LISTENING) is False
    assert pipeline.state == VoiceState.STOPPED

    await pipeline.start()
    pipeline.set_enabled(False)
    assert pipeline.interrupt(VoiceState.LISTENING) is False
    assert pipeline.state == VoiceState.STOPPED
    await pipeline.stop()

    # Now hit the exact lock-release race window in handle_audio_frame() via audio_level callback.
    race_pipeline = VoicePipeline(
        settings,
        audio,
        stt=None,
        tts=None,
        on_event=_disable_on_level,
        clock=lambda: 100.0,
    )
    pipeline_ref["p"] = race_pipeline
    await race_pipeline.start()
    try:
        race_pipeline._set_state(VoiceState.SPEAKING)
        # Allow first frame (100ms) without disabling by priming _last_level_emit.
        race_pipeline._last_level_emit = 100.0
        race_pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
        assert race_pipeline.state == VoiceState.SPEAKING

        # On the 2nd 100ms frame, audio_level emits after lock release and disables pipeline
        # right before handle_audio_frame calls self.interrupt(VoiceState.LISTENING).
        race_pipeline._last_level_emit = 0.0
        race_pipeline.handle_audio_frame(_make_frame(100, 0.1), rms=0.1)
        assert race_pipeline.enabled is False
        assert race_pipeline.state == VoiceState.STOPPED
        assert race_pipeline._segmenter._in_speech is False
    finally:
        await race_pipeline.stop()


async def test_cli_voice_pipeline_waits_for_first_delta_and_cancels_promptly() -> None:
    from alfred.cli import _build_voice_pipeline

    class _FakeAgent:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.allow_first = asyncio.Event()
            self.allow_second = asyncio.Event()
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True
            self.allow_first.set()
            self.allow_second.set()

        async def run_turn(
            self,
            _text: str,
            *,
            input_source: str = "text",
            on_delta: Any = None,
            on_tool_call: Any = None,
        ) -> str:
            assert input_source == "voice"
            self.started.set()
            await self.allow_first.wait()
            if self.cancelled:
                return ""
            on_delta("   ")
            on_delta("Hello.")
            await self.allow_second.wait()
            if self.cancelled:
                return "Hello."
            on_delta(" More text.")
            return "Hello. More text."

    settings = Settings()
    audio = _FakeAudioIO(aec_active=True)
    tts = _FakeTTS()
    agent = _FakeAgent()
    pipeline = _build_voice_pipeline(settings, agent, audio_io=audio, stt=None, tts=tts)
    await pipeline.start()
    try:
        pipeline._set_state(VoiceState.THINKING)
        turn_task = asyncio.create_task(pipeline.on_utterance("Hi Alfred"))
        await asyncio.wait_for(agent.started.wait(), timeout=1.0)
        # Before first non-empty delta, pipeline must remain THINKING (not SPEAKING).
        assert pipeline.state == VoiceState.THINKING

        # Release first delta: whitespace ignored, "Hello." transitions to SPEAKING.
        agent.allow_first.set()
        for _ in range(40):
            if pipeline.state == VoiceState.SPEAKING:
                break
            await asyncio.sleep(0.005)
        assert pipeline.state == VoiceState.SPEAKING

        # Interrupt while blocked waiting for second delta cancels agent and unblocks promptly.
        assert pipeline.interrupt(VoiceState.LISTENING) is True
        await asyncio.wait_for(turn_task, timeout=1.0)
        assert agent.cancelled is True
        assert pipeline.state == VoiceState.LISTENING
    finally:
        await pipeline.stop()


async def test_pipeline_two_step_wake_word_delivers_followup_command() -> None:
    settings = Settings()
    settings.voice.followup_seconds = 5.0
    audio = _FakeAudioIO(aec_active=True)
    stt = _FakeSTT(["Hey Alfred", "What time is it?"])
    utterances: list[str] = []
    events: list[tuple[str, dict[str, Any]]] = []

    def _on_utterance(text: str) -> None:
        utterances.append(text)

    def _on_event(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    pipeline = VoicePipeline(
        settings,
        audio,
        stt=stt,
        tts=None,
        on_utterance=_on_utterance,
        on_event=_on_event,
    )
    await pipeline.start()
    try:
        # Step 1: Say wake word alone in IDLE -> transitions to LISTENING.
        pipeline.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        pipeline.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)
        for _ in range(50):
            if pipeline.state == VoiceState.LISTENING:
                break
            await asyncio.sleep(0.01)
        assert pipeline.state == VoiceState.LISTENING
        assert utterances == []

        # Step 2: Say command while in LISTENING -> must be delivered to on_utterance.
        pipeline.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        pipeline.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)
        for _ in range(50):
            if utterances:
                break
            await asyncio.sleep(0.01)
        assert utterances == ["What time is it?"]
        transcript_events = [p for e, p in events if e == "transcript"]
        assert transcript_events[-1]["command_text"] == "What time is it?"
    finally:
        await pipeline.stop()


async def test_pipeline_wake_word_preserves_early_command_speech_and_inflight_utterance() -> None:
    # Case A: user begins speaking the command BEFORE STT finishes transcribing "Alfred".
    wake_gate = threading.Event()
    calls_a = {"n": 0}

    class _SlowWakeSTT:
        def transcribe(self, _pcm: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> str:
            calls_a["n"] += 1
            if calls_a["n"] == 1:
                wake_gate.wait(timeout=2.0)
                return "Alfred"
            return "Check my email"

    settings = Settings()
    settings.voice.followup_seconds = 5.0
    audio_a = _FakeAudioIO(aec_active=True)
    utterances_a: list[str] = []
    pipeline_a = VoicePipeline(
        settings,
        audio_a,
        stt=_SlowWakeSTT(),
        tts=None,
        on_utterance=lambda text: utterances_a.append(text),
    )
    await pipeline_a.start()
    try:
        # Finish speaking "Alfred" (triggers background STT blocked on wake_gate).
        pipeline_a.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        pipeline_a.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)
        for _ in range(50):
            if calls_a["n"] == 1:
                break
            await asyncio.sleep(0.01)
        assert calls_a["n"] == 1

        # Begin speaking "Check my email" while STT is still transcribing "Alfred".
        pipeline_a.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        assert pipeline_a._segmenter._in_speech is True

        # Release "Alfred" STT -> enters LISTENING while preserving in-progress speech.
        wake_gate.set()
        for _ in range(50):
            if pipeline_a.state == VoiceState.LISTENING:
                break
            await asyncio.sleep(0.01)
        assert pipeline_a.state == VoiceState.LISTENING
        assert pipeline_a._segmenter._in_speech is True

        # Trailing silence finishes "Check my email" -> delivered!
        pipeline_a.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)
        for _ in range(50):
            if utterances_a:
                break
            await asyncio.sleep(0.01)
        assert utterances_a == ["Check my email"]
    finally:
        wake_gate.set()
        await pipeline_a.stop()

    # Case B: command finished segmenting while still in IDLE (mode="wake") and completes
    # transcribing right after "Alfred" transitioned state to LISTENING (wake_followup).
    cmd_gate = threading.Event()
    calls_b = {"n": 0}

    class _OverlappingSTT:
        def transcribe(self, _pcm: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> str:
            calls_b["n"] += 1
            if calls_b["n"] == 1:
                return "Alfred"
            cmd_gate.wait(timeout=2.0)
            return "Open Safari"

    audio_b = _FakeAudioIO(aec_active=True)
    utterances_b: list[str] = []
    pipeline_b = VoicePipeline(
        settings,
        audio_b,
        stt=_OverlappingSTT(),
        tts=None,
        on_utterance=lambda text: utterances_b.append(text),
    )
    await pipeline_b.start()
    try:
        # Both utterances scheduled while still in IDLE (mode="wake").
        pipeline_b.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        pipeline_b.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)
        pipeline_b.handle_audio_frame(_make_frame(300, 0.1), rms=0.1)
        pipeline_b.handle_audio_frame(_make_frame(800, 0.001), rms=0.001)

        for _ in range(50):
            if pipeline_b.state == VoiceState.LISTENING and calls_b["n"] == 2:
                break
            await asyncio.sleep(0.01)
        assert pipeline_b.state == VoiceState.LISTENING

        cmd_gate.set()
        for _ in range(50):
            if utterances_b:
                break
            await asyncio.sleep(0.01)
        assert utterances_b == ["Open Safari"]
    finally:
        cmd_gate.set()
        await pipeline_b.stop()

