"""Sentence streaming buffer and local TTS (kokoro-onnx with macOS say PCM fallback)."""

from __future__ import annotations

import logging
import re
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

import numpy as np

from alfred.voice.audio_io import to_mono_f32

logger = logging.getLogger(__name__)

_DEFAULT_KOKORO_DIR = Path.home() / ".alfred" / "models" / "kokoro"
_CLOSING_CHARS = "\"')]}”’"
_OPENING_CHARS = "\"'([{“‘"
_DOTTED_ABBREV_RE = re.compile(r"(?:[a-z]\.)+[a-z]")
_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "vs",
        "etc",
        "st",
        "ave",
        "blvd",
        "rd",
        "no",
        "fig",
        "eq",
        "al",
        "inc",
        "ltd",
        "co",
        "corp",
        "dept",
        "univ",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)


class SentenceBuffer:
    """Incrementally split streamed LLM text deltas into speakable sentences."""

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, delta: str) -> list[str]:
        """Append a text delta and return any newly completed sentences."""
        if not delta:
            return []
        self._buf += delta
        sentences: list[str] = []

        while True:
            split_idx = self._find_boundary(self._buf)
            if split_idx is None:
                break
            candidate = self._buf[:split_idx].strip()
            self._buf = self._buf[split_idx:].lstrip()
            if candidate:
                sentences.append(candidate)

        return sentences

    def flush(self) -> str | None:
        """Return any buffered trailing text and reset the buffer."""
        remainder = self._buf.strip()
        self._buf = ""
        return remainder or None

    @staticmethod
    def _find_boundary(text: str) -> int | None:
        length = len(text)
        i = 0
        while i < length:
            ch = text[i]
            if ch == "\n":
                return i + 1
            if ch in ".!?":
                punct_end = i + 1
                while punct_end < length and text[punct_end] in ".!?":
                    punct_end += 1
                punct_count = punct_end - i

                end = punct_end
                while end < length and text[end] in _CLOSING_CHARS:
                    end += 1

                if ch == "." and punct_count == 1:
                    if not SentenceBuffer._is_period_boundary(text, i, end):
                        i = end
                        continue

                if end < length and not text[end].isspace():
                    i = end
                    continue
                return end
            i += 1
        return None

    @staticmethod
    def _is_period_boundary(text: str, dot_idx: int, after_idx: int) -> bool:
        length = len(text)
        # If the next char is already available and alphanumeric, this is a decimal or dotted token.
        if dot_idx + 1 < length and text[dot_idx + 1].isalnum():
            return False

        # Inspect the word immediately before the period.
        start = dot_idx
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        token = text[start:dot_idx].lstrip(_OPENING_CHARS).lower()

        if token in _ABBREVIATIONS:
            return False
        if _DOTTED_ABBREV_RE.fullmatch(token):
            return False
        if len(token) == 1 and token.isalpha():
            return False
        # Wait for the next character after trailing digits (e.g., "3." followed by "12").
        if token.isdigit() and after_idx == length:
            return False
        return True


def decode_wav_to_pcm_f32(wav_path: Path) -> tuple[np.ndarray, int]:
    """Decode a RIFF/WAVE file (including IEEE float32 from macOS say) to mono float32 PCM."""
    raw = wav_path.read_bytes()
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError(f"Not a valid RIFF/WAVE file: {wav_path}")

    audio_format: int | None = None
    channels: int = 0
    sample_rate: int = 0
    bits_per_sample: int = 0
    pcm_bytes: bytes | None = None

    pos = 12
    total_len = len(raw)
    while pos + 8 <= total_len:
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        payload_start = pos + 8
        payload_end = min(total_len, payload_start + chunk_size)

        if chunk_id == b"fmt ":
            if payload_end - payload_start < 16:
                raise ValueError(f"Truncated WAV fmt chunk in {wav_path}")
            (
                audio_format,
                channels,
                sample_rate,
                _byte_rate,
                _block_align,
                bits_per_sample,
            ) = struct.unpack_from("<HHIIHH", raw, payload_start)
            if audio_format == 0xFFFE and payload_end - payload_start >= 26:
                audio_format = struct.unpack_from("<H", raw, payload_start + 24)[0]
        elif chunk_id == b"data":
            pcm_bytes = raw[payload_start:payload_end]

        pos = payload_start + chunk_size + (chunk_size & 1)

    if audio_format is None or channels <= 0 or sample_rate <= 0:
        raise ValueError(f"Missing or invalid WAV fmt chunk in {wav_path}")
    if pcm_bytes is None or len(pcm_bytes) == 0:
        raise ValueError(f"WAV data chunk is empty in {wav_path}")

    if audio_format == 3 and bits_per_sample == 32:
        samples = np.frombuffer(pcm_bytes, dtype="<f4").astype(np.float32, copy=True)
    elif audio_format == 1 and bits_per_sample == 16:
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    elif audio_format == 1 and bits_per_sample == 32:
        samples = np.frombuffer(pcm_bytes, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(
            f"Unsupported WAV encoding (format={audio_format}, bits={bits_per_sample}) in {wav_path}"
        )

    if channels > 1:
        frame_count = samples.size // channels
        samples = samples[: frame_count * channels].reshape(frame_count, channels)
    return to_mono_f32(samples), int(sample_rate)


def _find_kokoro_assets(model_dir: Path) -> tuple[Path, Path] | None:
    if not model_dir.is_dir():
        return None
    model_candidates = [model_dir / "kokoro-v1.0.onnx", model_dir / "kokoro-v0_19.onnx"]
    model_path = next((p for p in model_candidates if p.is_file()), None)
    if model_path is None:
        model_path = next(iter(sorted(model_dir.glob("*.onnx"))), None)

    voice_candidates = [
        model_dir / "voices-v1.0.bin",
        model_dir / "voices.bin",
        model_dir / "voices.json",
    ]
    voices_path = next((p for p in voice_candidates if p.is_file()), None)
    if voices_path is None:
        voices_path = next(iter(sorted(model_dir.glob("voices*.bin"))), None)

    if model_path is None or voices_path is None:
        return None
    return model_path, voices_path


class LocalTTS:
    """Synthesize speech locally via kokoro-onnx with macOS say float32 PCM fallback."""

    def __init__(
        self,
        voice: str = "bm_george",
        fallback_voice: str = "Daniel",
        enable_kokoro: bool = True,
        model_dir: Path | None = None,
        *,
        say_binary: str = "/usr/bin/say",
    ) -> None:
        self.voice = voice
        self.fallback_voice = fallback_voice
        self.enable_kokoro = enable_kokoro
        self.model_dir = Path(model_dir) if model_dir is not None else _DEFAULT_KOKORO_DIR
        self._say_binary = say_binary
        self._kokoro: Any = None
        self._kokoro_unavailable = False
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[bytes] | None = None

    def _get_kokoro(self) -> Any | None:
        if not self.enable_kokoro or self._kokoro_unavailable:
            return None
        if self._kokoro is not None:
            return self._kokoro
        assets = _find_kokoro_assets(self.model_dir)
        if assets is None:
            self._kokoro_unavailable = True
            logger.info("Kokoro assets not found in %s; using macOS say fallback.", self.model_dir)
            return None
        model_path, voices_path = assets
        try:
            from kokoro_onnx import Kokoro

            self._kokoro = Kokoro(str(model_path), str(voices_path))
            return self._kokoro
        except Exception as exc:
            self._kokoro_unavailable = True
            logger.warning("Failed to load Kokoro TTS (%s); using macOS say fallback.", exc)
            return None

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        """Synthesize text into (mono float32 PCM, sample_rate)."""
        cleaned = text.strip()
        if not cleaned:
            return np.zeros(0, dtype=np.float32), 22050

        kokoro = self._get_kokoro()
        if kokoro is not None:
            try:
                samples, sample_rate = kokoro.create(cleaned, voice=self.voice)
                return to_mono_f32(samples), int(sample_rate)
            except Exception as exc:
                logger.warning("Kokoro synthesis failed (%s); falling back to macOS say.", exc)

        return self._synthesize_with_say(cleaned)

    def _synthesize_with_say(self, text: str) -> tuple[np.ndarray, int]:
        with tempfile.TemporaryDirectory(prefix="alfred_tts_") as tmpdir:
            tmp_wav = Path(tmpdir) / "speech.wav"
            cmd = [
                self._say_binary,
                "-v",
                self.fallback_voice,
                "--data-format=LEF32@22050",
                "-o",
                str(tmp_wav),
                "--",
                text,
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with self._proc_lock:
                self._active_proc = proc
            try:
                _stdout, stderr_bytes = proc.communicate()
                return_code = proc.returncode
            finally:
                with self._proc_lock:
                    if self._active_proc is proc:
                        self._active_proc = None

            if return_code != 0:
                stderr = stderr_bytes.decode("utf-8", errors="replace").strip() if stderr_bytes else ""
                raise RuntimeError(f"macOS say exited with code {return_code}: {stderr}")

            return decode_wav_to_pcm_f32(tmp_wav)

    def stop(self) -> None:
        """Terminate any in-progress macOS say synthesis subprocess."""
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
