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
