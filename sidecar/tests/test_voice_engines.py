"""Tests for hardware-AEC audio I/O, local STT, and local TTS engines."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from alfred.voice import audio_io
from alfred.voice.audio_io import AudioIO, compute_rms, create_audio_io, resample_audio
from alfred.voice.stt import LocalSTT, SpeechSegmenter
from alfred.voice.tts import LocalTTS, SentenceBuffer, decode_wav_to_pcm_f32


def _write_test_wav(
    path: Path,
    samples: np.ndarray,
    *,
    sample_rate: int = 22050,
    audio_format: int = 3,
    bits_per_sample: int = 32,
    channels: int = 1,
    include_junk: bool = True,
) -> None:
    """Write a synthetic RIFF/WAVE file, optionally with JUNK/FLLR chunks like macOS say."""
    if audio_format == 3 and bits_per_sample == 32:
        payload = np.asarray(samples, dtype="<f4").tobytes()
    elif audio_format == 1 and bits_per_sample == 16:
        pcm16 = np.clip(samples * 32767.0, -32768, 32767).astype("<i2")
        payload = pcm16.tobytes()
    else:
        raise ValueError(f"Unsupported synthetic WAV format: {audio_format}/{bits_per_sample}")

    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    fmt_body = struct.pack(
        "<HHIIHH",
        audio_format,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
    )

    chunks = bytearray()
    if include_junk:
        junk = b"\x00" * 27  # odd size to exercise RIFF word-alignment padding
        chunks += b"JUNK" + struct.pack("<I", len(junk)) + junk + b"\x00"
    chunks += b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    if include_junk:
        fllr = b"\x00" * 16
        chunks += b"FLLR" + struct.pack("<I", len(fllr)) + fllr
    chunks += b"data" + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        chunks += b"\x00"

    riff = b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks
    path.write_bytes(riff)


def test_sentence_buffer_streams_complete_sentences() -> None:
    buf = SentenceBuffer()
    emitted: list[str] = []

    chunks = [
        "Dr. Smith arrived at St. ",
        "Paul, e.g. via Highway 3.",
        "12, with Mrs. Lee and Mr. Patel vs. ",
        "the odds, etc. today. ",
        "Are we ready? ",
        "Yes! Let's check version 2.0\n",
        "Trailing fragment",
    ]
    for chunk in chunks:
        emitted.extend(buf.feed(chunk))

    assert emitted == [
        "Dr. Smith arrived at St. Paul, e.g. via Highway 3.12, with Mrs. Lee and Mr. Patel vs. the odds, etc. today.",
        "Are we ready?",
        "Yes!",
        "Let's check version 2.0",
    ]
    assert buf.flush() == "Trailing fragment"
    assert buf.flush() is None


def test_tts_falls_back_to_macos_say_when_kokoro_unavailable() -> None:
    tts = LocalTTS(voice="bm_george", fallback_voice="Daniel", enable_kokoro=False)
    pcm, sample_rate = tts.synthesize("Hello from Alfred.")

    assert isinstance(pcm, np.ndarray)
    assert pcm.dtype == np.float32
    assert pcm.ndim == 1
    assert pcm.size > 0
    assert sample_rate >= 16000
    assert float(np.max(np.abs(pcm))) > 0.0


def test_tts_kokoro_error_falls_back_to_say(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    class FakeKokoro:
        def __init__(self, model_path: str, voices_path: str) -> None:
            raise RuntimeError("corrupt onnx")

    (tmp_path / "kokoro-v1.0.onnx").write_bytes(b"fake")
    (tmp_path / "voices-v1.0.bin").write_bytes(b"fake")

    import sys
    import types

    fake_mod = types.SimpleNamespace(Kokoro=FakeKokoro)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", fake_mod)

    expected = np.linspace(-0.5, 0.5, 2205, dtype=np.float32)

    class FakeProc:
        def __init__(self, cmd: list[str], **_kwargs) -> None:
            calls.append(cmd)
            out_idx = cmd.index("-o") + 1
            _write_test_wav(Path(cmd[out_idx]), expected, sample_rate=22050)
            self.returncode = 0

        def communicate(self, timeout=None) -> tuple[bytes, bytes]:
            return b"", b""

        def poll(self) -> int:
            return 0

        def terminate(self) -> None:
            pass

    monkeypatch.setattr("alfred.voice.tts.subprocess.Popen", FakeProc)

    tts = LocalTTS(
        voice="bm_george",
        fallback_voice="Daniel",
        enable_kokoro=True,
        model_dir=tmp_path,
    )
    pcm, sr = tts.synthesize("Fallback works.")
    assert calls
    assert calls[0][0] == "/usr/bin/say"
    assert sr == 22050
    assert pcm.dtype == np.float32
    assert np.allclose(pcm, expected, atol=1e-6)


def test_decode_wav_to_pcm_f32_handles_float32_and_int16_and_stereo(tmp_path: Path) -> None:
    mono_ref = np.array([0.0, 0.25, -0.5, 0.75], dtype=np.float32)
    wav_f32 = tmp_path / "float32.wav"
    _write_test_wav(wav_f32, mono_ref, sample_rate=22050, audio_format=3, bits_per_sample=32)
    decoded, sr = decode_wav_to_pcm_f32(wav_f32)
    assert sr == 22050
    assert decoded.dtype == np.float32
    assert np.allclose(decoded, mono_ref, atol=1e-6)

    stereo_i16 = np.array([[0.5, -0.5], [0.2, 0.6]], dtype=np.float32)
    wav_i16 = tmp_path / "stereo_i16.wav"
    _write_test_wav(
        wav_i16,
        stereo_i16,
        sample_rate=16000,
        audio_format=1,
        bits_per_sample=16,
        channels=2,
        include_junk=False,
    )
    decoded_i16, sr_i16 = decode_wav_to_pcm_f32(wav_i16)
    assert sr_i16 == 16000
    assert decoded_i16.shape == (2,)
    assert np.allclose(decoded_i16, np.array([0.0, 0.4], dtype=np.float32), atol=1e-3)

    empty_wav = tmp_path / "empty.wav"
    _write_test_wav(empty_wav, np.zeros(0, dtype=np.float32), sample_rate=22050)
    with pytest.raises(ValueError, match="empty"):
        decode_wav_to_pcm_f32(empty_wav)


def test_create_audio_io_falls_back_cleanly_when_aec_fails(monkeypatch) -> None:
    def boom() -> None:
        raise RuntimeError("VoiceProcessingIO unavailable")

    monkeypatch.setattr(audio_io, "AVAudioEngineIO", boom)

    io = create_audio_io()
    assert isinstance(io, AudioIO)
    assert io.aec_active is False
    assert io.is_playing() is False


def test_speech_segmenter_and_lazy_local_stt() -> None:
    seg = SpeechSegmenter(
        sample_rate=16000,
        rms_threshold=0.02,
        silence_ms=200,
        min_speech_ms=100,
        pre_roll_ms=50,
    )
    silence = np.zeros(1600, dtype=np.float32)  # 100 ms
    speech = np.full(1600, 0.1, dtype=np.float32)  # 100 ms

    assert seg.push(silence) is None
    assert seg.push(speech) is None
    assert seg.push(speech) is None
    assert seg.push(silence) is None
    utterance = seg.push(silence)
    assert utterance is not None
    assert utterance.dtype == np.float32
    # Includes 50 ms pre-roll (800) + 200 ms speech (3200) + 200 ms trailing silence (3200)
    assert utterance.size == 7200

    # Short blip below min_speech_ms is discarded after trailing silence.
    tiny_blip = np.full(400, 0.1, dtype=np.float32)  # 25 ms
    assert seg.push(tiny_blip) is None
    assert seg.push(silence) is None
    assert seg.push(silence) is None

    seen: dict[str, object] = {}

    def fake_transcribe(audio: np.ndarray, **kwargs) -> dict[str, str]:
        seen["shape"] = audio.shape
        seen["dtype"] = audio.dtype
        seen["kwargs"] = kwargs
        return {"text": "  hello Alfred  "}

    stt = LocalSTT(model_name="test/whisper", transcribe_fn=fake_transcribe)
    assert stt.transcribe(np.zeros(0, dtype=np.float32)) == ""
    assert not seen

    text = stt.transcribe(np.ones(24000, dtype=np.float32), sample_rate=24000)
    assert text == "hello Alfred"
    assert seen["shape"] == (16000,)
    assert seen["dtype"] == np.float32
    assert seen["kwargs"] == {"path_or_hf_repo": "test/whisper"}


def test_resample_audio_and_compute_rms() -> None:
    sig = np.linspace(0.0, 1.0, 48000, dtype=np.float32)
    resampled = resample_audio(sig, src_rate=48000, dst_rate=16000)
    assert resampled.dtype == np.float32
    assert resampled.size == 16000
    assert compute_rms(np.full(100, 0.5, dtype=np.float32)) == pytest.approx(0.5)
    assert compute_rms(np.zeros(0, dtype=np.float32)) == 0.0
