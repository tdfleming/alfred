"""Speech detection with the real model, on a computer voice and made-up noises."""

from __future__ import annotations

import hashlib
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from alfred.config import Settings
from alfred.tools.safety import SafetyGuard
from alfred.voice.pipeline import VoicePipeline, VoiceState
from alfred.voice.speech import MODEL_PATH, SpeechDetector
from alfred.voice.wake import SENSITIVITY, WakeWordMatcher

RATE = 16_000
SOUNDS = Path(__file__).parent / "sounds"


def _voice(name: str) -> np.ndarray:
    with wave.open(str(SOUNDS / f"{name}.wav")) as clip:
        sound = np.frombuffer(clip.readframes(clip.getnframes()), "<i2").astype(np.float32) / 32768
    return sound * 0.07 / float(np.sqrt(np.mean(sound**2)))


def _typing() -> np.ndarray:
    rng = np.random.default_rng(4)
    sound = np.zeros(2 * RATE)
    for start in range(0, sound.size - 640, 1900):
        sound[start : start + 640] += 0.35 * rng.standard_normal(640) * np.exp(-np.arange(640) / 128)
    return sound


def _vacuum() -> np.ndarray:
    t = np.arange(2 * RATE) / RATE
    hum = 0.05 * sum(np.sin(2 * np.pi * 120 * n * t) / n for n in range(1, 12))
    return hum + 0.03 * np.random.default_rng(5).standard_normal(t.size)


def _in_a_room(sound: np.ndarray) -> np.ndarray:
    """Put quiet before and after, as in a real room."""
    room = 0.002 * np.random.default_rng(6).standard_normal(sound.size + 3 * RATE)
    room[int(1.5 * RATE) : int(1.5 * RATE) + sound.size] += sound
    return room.astype(np.float32)


def _pipeline(**voice: Any) -> tuple[VoicePipeline, list[np.ndarray], list[str]]:
    settings = Settings()
    for key, value in voice.items():
        setattr(settings.voice, key, value)
    audio = SimpleNamespace(aec_active=True, stop_playback=lambda: None, is_playing=lambda: True)
    interrupts: list[str] = []
    pipeline = VoicePipeline(
        settings,
        audio,  # type: ignore[arg-type]
        speech_detector=SpeechDetector(),
        on_interrupt=lambda: interrupts.append("stop"),
    )
    heard: list[np.ndarray] = []
    pipeline._schedule_utterance = lambda sound, **_: heard.append(sound)  # type: ignore[method-assign]
    pipeline._state = VoiceState.IDLE
    return pipeline, heard, interrupts


def _play(pipeline: VoicePipeline, sound: np.ndarray, sizes: tuple[int, ...] = (512,)) -> None:
    at = turn = 0
    while at < sound.size:
        size = sizes[turn % len(sizes)]
        pipeline.handle_audio_frame(sound[at : at + size])
        at, turn = at + size, turn + 1


def test_the_model_is_the_one_that_was_reviewed() -> None:
    digest = hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest()
    assert digest == "59892301a48e373121ff29ef512598b4e5ff7ebba1a461e05d490fb3c21b354b"


# The Mac's microphone delivers pieces of other sizes than the model needs.
@pytest.mark.parametrize("sizes", [(512,), (341, 342), (1600,), (100, 700, 3)])
@pytest.mark.parametrize("name", ["yes", "stop", "email"])
def test_speech_is_heard_whole(name: str, sizes: tuple[int, ...]) -> None:
    pipeline, heard, _ = _pipeline()
    _play(pipeline, _in_a_room(_voice(name)), sizes)
    assert len(heard) == 1
    assert heard[0].size >= _voice(name).size * 0.9


@pytest.mark.parametrize("noise", [_typing, _vacuum])
def test_other_sounds_are_ignored(noise: Any) -> None:
    pipeline, heard, _ = _pipeline()
    _play(pipeline, _in_a_room(noise()))
    assert heard == []

    # As before this setting existed.
    pipeline, heard, _ = _pipeline(listen_for="loudness")
    _play(pipeline, _in_a_room(noise()))
    assert heard
    assert pipeline.speech_detection == "loudness"


def test_stop_interrupts_but_noise_does_not() -> None:
    for sound, expected in ((_voice("stop"), 1), (_typing(), 0), (_vacuum(), 0)):
        pipeline, _, interrupts = _pipeline()
        pipeline._state = VoiceState.SPEAKING
        _play(pipeline, _in_a_room(sound))
        assert len(interrupts) == expected


class _Broken:
    def run(self, *_: Any) -> Any:
        raise RuntimeError("no")


def test_loudness_is_used_if_the_model_fails() -> None:
    pipeline, heard, _ = _pipeline()
    pipeline._speech_detector = SpeechDetector(_Broken())
    _play(pipeline, _in_a_room(_voice("email")))
    assert len(heard) == 1
    assert pipeline.speech_detection == "failed"


def test_a_missing_model_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("alfred.voice.speech.MODEL_PATH", tmp_path / "missing.onnx")
    detector = SpeechDetector()
    assert detector.load() is False
    assert detector.hears_speech(np.zeros(512, np.float32), True) is None


def _wakes(text: str, setting: str, name: str = "alfred") -> bool:
    return WakeWordMatcher(name, ("alfrad",), SENSITIVITY[setting]).match(text).matched


def test_wake_word_sensitivity() -> None:
    for setting in SENSITIVITY:
        assert _wakes("Alfred, what time is it?", setting)
        assert _wakes("Alfrad, what time is it?", setting)
        assert _wakes("Al Fred, what time is it?", setting)
    assert [_wakes("Elfred, hello", s) for s in SENSITIVITY] == [False, True, True]
    assert [_wakes("Afraid so.", s) for s in SENSITIVITY] == [False, False, True]
    # In a short name, two wrong letters would match almost anything.
    assert [_wakes("Mix it", s, "max") for s in SENSITIVITY] == [False, True, True]
    assert not _wakes("Mad it", "relaxed", "jax")


@pytest.mark.parametrize(
    "opening", ["Hey", "Hi", "Hello,", "Okay,", "OK", "O.K.", "Good morning,", "Good evening"]
)
def test_openings_before_the_wake_word(opening: str) -> None:
    match = WakeWordMatcher().match(f"{opening} Alfred, open Safari")
    assert match.matched and match.command_text == "open Safari"


def test_an_opening_alone_does_not_wake_him() -> None:
    for text in ("Okay, open Safari", "Good morning", "Hello there", "Hey"):
        assert not WakeWordMatcher().match(text).matched


def test_default_settings() -> None:
    voice = Settings().voice
    assert (voice.wake_sensitivity, voice.listen_for) == ("normal", "speech")


def test_alfred_cannot_change_his_own_hotkeys(tmp_path: Path) -> None:
    guard = SafetyGuard(Settings(data_dir=str(tmp_path)))
    assert guard.check_path_access(tmp_path / "hotkeys.json")[0] is False
