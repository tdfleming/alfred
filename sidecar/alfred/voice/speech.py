"""Tells speech from other sounds with Silero VAD, a small model that runs on this Mac."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Silero VAD 6.3, MIT licence, from github.com/snakers4/silero-vad.
MODEL_PATH = Path(__file__).with_name("silero_vad_16k_op15.onnx")


class SpeechDetector:
    """Judges 16 kHz sound in pieces of 32 ms, whatever size the microphone delivers.

    The limits come from the trial in docs/superpowers/specs/2027-01-02-voice-design.md.
    """

    PIECE = 512
    START = 0.5
    # Once someone is speaking, quieter moments still count.
    CONTINUE = 0.35
    _CONTEXT = 64

    def __init__(self, session: Any | None = None) -> None:
        self._session = session
        self.failed = False
        self.reset()

    def reset(self) -> None:
        """Forget what was heard, before unrelated sound starts."""
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(self._CONTEXT, dtype=np.float32)
        self._waiting = np.zeros(0, dtype=np.float32)
        self._speaking = False

    def load(self) -> bool:
        """Load the model. Returns False, and stays off, if it can't run here."""
        if self._session is None and not self.failed:
            try:
                import onnxruntime

                options = onnxruntime.SessionOptions()
                options.inter_op_num_threads = options.intra_op_num_threads = 1
                self._session = onnxruntime.InferenceSession(
                    str(MODEL_PATH), sess_options=options, providers=["CPUExecutionProvider"]
                )
            except Exception:
                logger.exception("Speech detection could not start, so loudness is used instead")
                self.failed = True
        return not self.failed

    def hears_speech(self, frame: np.ndarray, loud: bool) -> bool | None:
        """Return whether someone is speaking, or None if the model can't say.

        Speech has to be loud enough to begin, but not to continue.
        """
        if not self.load():
            return None
        sound = np.concatenate((self._waiting, frame)) if self._waiting.size else frame
        heard = self._speaking
        judged = False
        try:
            while sound.size >= self.PIECE:
                chance = self._judge(sound[: self.PIECE])
                sound = sound[self.PIECE :]
                self._speaking = chance >= self.CONTINUE if self._speaking else (
                    loud and chance >= self.START
                )
                heard = self._speaking or (judged and heard)
                judged = True
        except Exception:
            logger.exception("Speech detection stopped, so loudness is used instead")
            self.failed = True
            return None
        self._waiting = sound.copy()
        return heard

    def _judge(self, piece: np.ndarray) -> float:
        sound = np.concatenate((self._context, piece))[None].astype(np.float32, copy=False)
        chance, self._state = self._session.run(
            None,
            {"input": sound, "state": self._state, "sr": np.array(16_000, dtype=np.int64)},
        )
        self._context = sound[0, -self._CONTEXT :]
        return float(chance[0, 0])
