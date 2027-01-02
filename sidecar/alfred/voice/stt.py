"""Local speech-to-text via lazy-loaded mlx-whisper and RMS VAD segmentation."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from typing import Any

import numpy as np

from alfred.voice.audio_io import CAPTURE_SAMPLE_RATE, compute_rms, resample_audio, to_mono_f32


class NoiseFloor:
    """Tracks background noise so the speech threshold can rise in a noisy room.

    macOS voice processing amplifies a quiet room until its noise can pass a fixed threshold.
    Every moment then counts as speech, and an utterance never ends.
    """

    WINDOW_MS = 3000.0
    MIN_HISTORY_MS = 1000.0
    # Speech has short gaps, so its quietest tenth is close to the background level.
    QUIET_PERCENTILE = 10
    SPEECH_RATIO = 2.5
    # Keeps long, loud speech from raising the threshold until Alfred cannot hear it.
    MAX_THRESHOLD = 0.06

    def __init__(self) -> None:
        self._levels: deque[tuple[float, float]] = deque()
        self._total_ms = 0.0

    def update(self, level: float, frame_ms: float) -> float:
        """Add a frame's level and return the level speech must exceed, or 0 if unknown."""
        self._levels.append((level, frame_ms))
        self._total_ms += frame_ms
        while self._total_ms - self._levels[0][1] >= self.WINDOW_MS:
            self._total_ms -= self._levels.popleft()[1]
        if self._total_ms < self.MIN_HISTORY_MS:
            return 0.0
        floor = float(np.percentile([lvl for lvl, _ in self._levels], self.QUIET_PERCENTILE))
        return min(floor * self.SPEECH_RATIO, self.MAX_THRESHOLD)


class SpeechSegmenter:
    """RMS-energy VAD segmenter that accumulates utterances until trailing silence."""

    def __init__(
        self,
        *,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        rms_threshold: float = 0.015,
        silence_ms: int = 700,
        min_speech_ms: int = 150,
        max_utterance_ms: int = 30000,
        pre_roll_ms: int = 200,
    ) -> None:
        self.sample_rate = sample_rate
        self.rms_threshold = rms_threshold
        self.silence_ms = silence_ms
        self.min_speech_ms = min_speech_ms
        self.max_utterance_ms = max_utterance_ms
        self.pre_roll_samples = max(0, int(round(sample_rate * pre_roll_ms / 1000.0)))

        self._pre_roll = np.zeros(0, dtype=np.float32)
        self._frames: list[np.ndarray] = []
        self._in_speech = False
        self._speech_ms = 0.0
        self._silence_accum_ms = 0.0
        self._total_ms = 0.0

    def reset(self) -> None:
        """Clear accumulated audio and VAD state."""
        self._pre_roll = np.zeros(0, dtype=np.float32)
        self._frames.clear()
        self._in_speech = False
        self._speech_ms = 0.0
        self._silence_accum_ms = 0.0
        self._total_ms = 0.0

    def push(
        self,
        pcm_f32: np.ndarray,
        rms: float | None = None,
        noise_threshold: float = 0.0,
        is_speech: bool | None = None,
    ) -> np.ndarray | None:
        """Feed a PCM frame; return a completed utterance float32 array or None.

        Without `is_speech`, anything loud enough counts.
        """
        frame = to_mono_f32(pcm_f32)
        if frame.size == 0:
            return None

        level = compute_rms(frame) if rms is None else float(rms)
        frame_ms = (frame.size / self.sample_rate) * 1000.0
        if is_speech is None:
            is_speech = level >= max(self.rms_threshold, noise_threshold)

        if not self._in_speech:
            if not is_speech:
                self._append_pre_roll(frame)
                return None
            self._in_speech = True
            if self._pre_roll.size > 0:
                self._frames.append(self._pre_roll)
                self._pre_roll = np.zeros(0, dtype=np.float32)
            self._frames.append(frame)
            self._speech_ms = frame_ms
            self._silence_accum_ms = 0.0
            self._total_ms = frame_ms
            return None

        self._frames.append(frame)
        self._total_ms += frame_ms
        if is_speech:
            self._speech_ms += frame_ms
            self._silence_accum_ms = 0.0
        else:
            self._silence_accum_ms += frame_ms

        if self._silence_accum_ms >= self.silence_ms or self._total_ms >= self.max_utterance_ms:
            return self.flush()
        return None

    def flush(self) -> np.ndarray | None:
        """Finalize and return the current utterance if it meets min_speech_ms."""
        if not self._in_speech or not self._frames:
            self.reset()
            return None
        utterance = np.concatenate(self._frames).astype(np.float32, copy=False)
        enough_speech = self._speech_ms >= self.min_speech_ms
        self.reset()
        return utterance if enough_speech else None

    def _append_pre_roll(self, frame: np.ndarray) -> None:
        if self.pre_roll_samples <= 0:
            return
        combined = np.concatenate((self._pre_roll, frame)) if self._pre_roll.size else frame
        if combined.size > self.pre_roll_samples:
            combined = combined[-self.pre_roll_samples :]
        self._pre_roll = np.ascontiguousarray(combined, dtype=np.float32)


class LocalSTT:
    """Lazy-loading wrapper around mlx-whisper transcription."""

    def __init__(
        self,
        model_name: str = "mlx-community/whisper-large-v3-turbo",
        *,
        transcribe_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.model_name = model_name
        self._transcribe_fn = transcribe_fn
        self._lock = threading.Lock()

    def _get_transcribe_fn(self) -> Callable[..., Any]:
        if self._transcribe_fn is None:
            import mlx_whisper  # type: ignore[import-not-found]

            self._transcribe_fn = mlx_whisper.transcribe
        return self._transcribe_fn

    def transcribe(self, pcm_f32: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> str:
        """Transcribe mono float32 audio (resampling to 16 kHz if needed)."""
        audio = to_mono_f32(pcm_f32)
        if audio.size == 0:
            return ""
        if sample_rate != CAPTURE_SAMPLE_RATE:
            audio = resample_audio(audio, sample_rate, CAPTURE_SAMPLE_RATE)

        with self._lock:
            fn = self._get_transcribe_fn()
            result = fn(audio, path_or_hf_repo=self.model_name)
        if isinstance(result, dict):
            return str(result.get("text", "")).strip()
        return str(result).strip()
