"""Tests for hardware-AEC audio I/O, local STT, and local TTS engines."""

from __future__ import annotations

import struct
import threading
import types
from pathlib import Path

import numpy as np
import pytest

from alfred.voice import audio_io
from alfred.voice.audio_io import (
    AVAudioEngineIO,
    AudioIO,
    StreamResampler,
    compute_rms,
    create_audio_io,
    resample_audio,
)
from alfred.voice.stt import LocalSTT, SpeechSegmenter
from alfred.voice.tts import (
    LocalTTS,
    SentenceBuffer,
    clean_text_for_speech,
    decode_wav_to_pcm_f32,
    infer_kokoro_lang,
)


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
    assert calls[0][-2:] == ["--", "Fallback works."]
    assert sr == 22050
    assert pcm.dtype == np.float32
    assert np.allclose(pcm, expected, atol=1e-6)


def test_tts_say_passes_end_of_options_before_leading_dash_text(monkeypatch) -> None:
    calls: list[list[str]] = []
    expected = np.linspace(-0.25, 0.25, 1102, dtype=np.float32)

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

    tts = LocalTTS(voice="bm_george", fallback_voice="Daniel", enable_kokoro=False)
    pcm, sr = tts.synthesize("-5 degrees")
    assert calls
    assert calls[0][-2:] == ["--", "-5 degrees"]
    assert sr == 22050
    assert np.allclose(pcm, expected, atol=1e-6)


def test_tts_sample_voice_and_speed_apply_to_one_call_only() -> None:
    calls: list[dict[str, object]] = []

    class FakeKokoro:
        def create(self, _text: str, **kwargs: object) -> tuple[np.ndarray, int]:
            calls.append(kwargs)
            return np.zeros(10, dtype=np.float32), 24000

    tts = LocalTTS(voice="bm_george")
    tts._kokoro = FakeKokoro()
    tts.synthesize("Hello", voice="af_heart", speed=1.2)
    tts.synthesize("Hello")
    assert calls == [
        {"voice": "af_heart", "speed": 1.2, "lang": "en-us"},
        {"voice": "bm_george", "speed": 1.0, "lang": "en-gb"},
    ]


def test_infer_kokoro_lang_and_clean_text_for_speech() -> None:
    assert infer_kokoro_lang("bm_george") == "en-gb"
    assert infer_kokoro_lang("bf_emma") == "en-gb"
    assert infer_kokoro_lang("am_michael") == "en-us"
    assert infer_kokoro_lang("af_heart") == "en-us"
    assert infer_kokoro_lang("custom_voice") == "en-us"

    md = (
        "## Status\n\n"
        "Here is **bold**, *italic*, `code_var`, and [Hyperbox](https://example.com) "
        "plus https://ignored.example/path.\n"
        "- First bullet\n"
        "- Second bullet\n"
        "```python\nprint('skip me')\n```\n"
        "| Col | Val |\n| --- | --- |\n| CPU | 14% |"
    )
    cleaned = clean_text_for_speech(md)
    assert "print('skip me')" not in cleaned
    assert "https://" not in cleaned
    assert "**" not in cleaned
    assert "`" not in cleaned
    assert "#" not in cleaned
    assert "Status" in cleaned
    assert "bold" in cleaned
    assert "italic" in cleaned
    assert "code_var" in cleaned
    assert "Hyperbox" in cleaned
    assert "First bullet" in cleaned
    assert "Second bullet" in cleaned
    # Preserve leading negative numbers verbatim.
    assert clean_text_for_speech("-5 degrees") == "-5 degrees"


def test_tts_uses_kokoro_with_inferred_lang_speed_and_set_voice(
    tmp_path: Path, monkeypatch
) -> None:
    create_calls: list[dict[str, object]] = []
    expected = np.linspace(-0.2, 0.2, 2400, dtype=np.float32)

    class FakeKokoro:
        def __init__(self, model_path: str, voices_path: str) -> None:
            self.model_path = model_path
            self.voices_path = voices_path

        def get_voices(self) -> list[str]:
            return ["bm_george", "am_michael"]

        def create(self, text: str, voice: str, speed: float = 1.0, lang: str = "en-us"):
            create_calls.append(
                {"text": text, "voice": voice, "speed": speed, "lang": lang}
            )
            return expected, 24000

    (tmp_path / "kokoro-v1.0.onnx").write_bytes(b"fake")
    (tmp_path / "voices-v1.0.bin").write_bytes(b"fake")

    import sys

    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=FakeKokoro))

    tts = LocalTTS(voice="bm_george", model_dir=tmp_path, speed=1.1)
    assert tts.engine == "kokoro"

    pcm, sr = tts.synthesize("**Hello**, sir.")
    assert sr == 24000
    assert np.allclose(pcm, expected, atol=1e-6)
    assert create_calls[-1] == {
        "text": "Hello, sir.",
        "voice": "bm_george",
        "speed": 1.1,
        "lang": "en-gb",
    }

    assert [v["id"] for v in tts.available_voices()] == ["bm_george", "am_michael"]

    tts.set_voice("am_michael", speed=0.95)
    tts.synthesize("Checking status.")
    assert create_calls[-1] == {
        "text": "Checking status.",
        "voice": "am_michael",
        "speed": 0.95,
        "lang": "en-us",
    }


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

    # Constant-step indexing: interior slope of 1024 samples at 48 kHz -> 341 at 16 kHz is 3.0/1023.
    ramp = np.linspace(0.0, 1.0, 1024, dtype=np.float32)
    ramp_16k = resample_audio(ramp, src_rate=48000, dst_rate=16000)
    assert ramp_16k.size == 341
    interior_diffs = np.diff(ramp_16k[60:-60])
    assert np.allclose(interior_diffs, 3.0 / 1023.0, atol=1e-6)

    # Anti-aliasing: 12 kHz tone (above 8 kHz Nyquist) is heavily attenuated while 1 kHz passes.
    t = np.arange(4800, dtype=np.float32) / 48000.0
    hi_tone = np.sin(2.0 * np.pi * 12000.0 * t).astype(np.float32)
    lo_tone = np.sin(2.0 * np.pi * 1000.0 * t).astype(np.float32)
    hi_ds = resample_audio(hi_tone, src_rate=48000, dst_rate=16000)
    lo_ds = resample_audio(lo_tone, src_rate=48000, dst_rate=16000)
    assert compute_rms(hi_ds[40:-40]) < 0.01
    assert compute_rms(lo_ds[40:-40]) == pytest.approx(np.sqrt(0.5), abs=0.05)


def test_stream_resampler_is_continuous_across_chunk_boundaries() -> None:
    t = np.arange(1024 * 6, dtype=np.float32) / 48000.0
    wave = np.sin(2.0 * np.pi * 440.0 * t).astype(np.float32)

    full = StreamResampler(48000, 16000).process(wave)
    chunked_rs = StreamResampler(48000, 16000)
    chunks = [chunked_rs.process(wave[i : i + 1024]) for i in range(0, wave.size, 1024)]
    joined = np.concatenate(chunks)

    assert joined.shape == full.shape
    assert np.allclose(joined, full, atol=1e-6)

    # Also verify non-integer ratio (44.1 kHz -> 16 kHz) matches single-shot streaming.
    t44 = np.arange(1024 * 5, dtype=np.float32) / 44100.0
    wave44 = np.sin(2.0 * np.pi * 500.0 * t44).astype(np.float32)
    full44 = StreamResampler(44100, 16000).process(wave44)
    rs44 = StreamResampler(44100, 16000)
    joined44 = np.concatenate([rs44.process(wave44[i : i + 1024]) for i in range(0, wave44.size, 1024)])
    assert joined44.shape == full44.shape
    assert np.allclose(joined44, full44, atol=1e-6)

    # Tiny chunks (1 sample at a time) must retain boundary sample and never yield negative _pos.
    tiny_src = np.linspace(-0.5, 0.5, 128, dtype=np.float32)
    full_up = StreamResampler(16000, 24000).process(tiny_src)
    rs_up = StreamResampler(16000, 24000)
    parts_up = []
    for sample in tiny_src:
        parts_up.append(rs_up.process(np.array([sample], dtype=np.float32)))
        assert rs_up._pos >= 0.0
    assert np.allclose(np.concatenate(parts_up), full_up, atol=1e-6)

    # Explicit case: buf.size == 1 and 0 < _pos < 1 retains buf[-1] and keeps _pos unchanged.
    rs_edge = StreamResampler(16000, 24000)
    rs_edge._pos = 0.75
    assert rs_edge.process(np.array([0.2], dtype=np.float32)).size == 0
    assert rs_edge._pos == pytest.approx(0.75)
    assert np.allclose(rs_edge._interp_buf, np.array([0.2], dtype=np.float32))
    out_edge = rs_edge.process(np.array([0.6], dtype=np.float32))
    assert np.allclose(out_edge[:1], np.array([0.5], dtype=np.float32), atol=1e-6)


def test_sentence_buffer_respects_abbreviations_before_closing_punctuation() -> None:
    buf = SentenceBuffer()
    emitted = buf.feed('(e.g.) next item. "Dr." Smith said "hi." Done!')
    assert emitted == [
        "(e.g.) next item.",
        '"Dr." Smith said "hi."',
        "Done!",
    ]
    assert buf.flush() is None

    # Trailing closing quote on an abbreviation should still not split mid-sentence.
    buf2 = SentenceBuffer()
    assert buf2.feed('(etc.) ') == []
    assert buf2.feed("and more.") == ["(etc.) and more."]


def _make_fake_av_audio_engine_io(player_impl) -> AVAudioEngineIO:
    class FakeChannelData:
        def __init__(self, arr: np.ndarray) -> None:
            self._arr = arr

        def as_buffer(self, count: int) -> memoryview:
            return memoryview(self._arr[:count])

    class FakeBuffer:
        def __init__(self, capacity: int) -> None:
            self._arr = np.zeros(capacity, dtype=np.float32)

        def initWithPCMFormat_frameCapacity_(self, _fmt, capacity: int):
            return FakeBuffer(capacity)

        def setFrameLength_(self, _n: int) -> None:
            pass

        def floatChannelData(self):
            return (FakeChannelData(self._arr),)

    fake_av = types.SimpleNamespace(
        AVAudioPCMBuffer=types.SimpleNamespace(alloc=lambda: FakeBuffer(0)),
        AVAudioPlayerNodeCompletionDataPlayedBack=2,
    )
    fake_engine = types.SimpleNamespace(isRunning=lambda: True)

    io = object.__new__(AVAudioEngineIO)
    io._av = fake_av
    io._engine = fake_engine
    io._playback_format = object()
    io._playback_sample_rate = 24000
    io._player = player_impl
    io._lock = threading.Lock()
    io._player_lock = threading.Lock()
    io._tap_installed = False
    io._on_frame = None
    io._pending_buffers = 0
    io._playback_generation = 0
    io.aec_active = True
    return io


def test_av_audio_engine_io_scheduling_failure_does_not_leak_pending_count() -> None:
    class FailingPlayer:
        def __init__(self) -> None:
            self._playing = False

        def isPlaying(self) -> bool:
            return self._playing

        def play(self) -> None:
            self._playing = True

        def stop(self) -> None:
            self._playing = False

        def scheduleBuffer_completionCallbackType_completionHandler_(self, _buf, _ctype, _cb) -> None:
            raise RuntimeError("schedule failed")

    io = _make_fake_av_audio_engine_io(FailingPlayer())
    with pytest.raises(RuntimeError, match="schedule failed"):
        io.play_pcm(np.ones(240, dtype=np.float32), 24000)
    assert io.is_playing() is False


def test_av_audio_engine_io_play_and_stop_are_serialized_without_deadlock() -> None:
    entered_schedule = threading.Event()
    allow_schedule_return = threading.Event()
    events: list[str] = []
    saved_cb = []

    class SynchronizedPlayer:
        def __init__(self) -> None:
            self._playing = False

        def isPlaying(self) -> bool:
            return self._playing

        def play(self) -> None:
            self._playing = True
            events.append("play")

        def stop(self) -> None:
            self._playing = False
            events.append("stop")
            # Simulate synchronous completion callback during stop().
            for cb in list(saved_cb):
                cb(2)

        def scheduleBuffer_completionCallbackType_completionHandler_(self, _buf, _ctype, cb) -> None:
            saved_cb.append(cb)
            events.append("schedule_enter")
            entered_schedule.set()
            assert allow_schedule_return.wait(timeout=2.0)
            events.append("schedule_exit")

    io = _make_fake_av_audio_engine_io(SynchronizedPlayer())
    play_thread = threading.Thread(
        target=lambda: io.play_pcm(np.ones(240, dtype=np.float32), 24000)
    )
    play_thread.start()
    assert entered_schedule.wait(timeout=2.0)

    stop_thread = threading.Thread(target=io.stop_playback)
    stop_thread.start()
    # stop_playback must block on _player_lock until play_pcm finishes scheduling.
    stop_thread.join(timeout=0.05)
    assert stop_thread.is_alive()

    allow_schedule_return.set()
    play_thread.join(timeout=2.0)
    stop_thread.join(timeout=2.0)
    assert not play_thread.is_alive()
    assert not stop_thread.is_alive()
    assert events == ["play", "schedule_enter", "schedule_exit", "stop"]
    assert io.is_playing() is False


def test_av_audio_engine_io_sync_completion_in_schedule_does_not_leak_or_deadlock() -> None:
    class ImmediateCompletePlayer:
        def __init__(self) -> None:
            self._playing = False

        def isPlaying(self) -> bool:
            return self._playing

        def play(self) -> None:
            self._playing = True

        def stop(self) -> None:
            self._playing = False

        def scheduleBuffer_completionCallbackType_completionHandler_(self, _buf, _ctype, cb) -> None:
            cb(2)

    io = _make_fake_av_audio_engine_io(ImmediateCompletePlayer())
    io.play_pcm(np.ones(240, dtype=np.float32), 24000)
    assert io.is_playing() is False


def test_av_audio_engine_io_stop_capture_waits_for_in_flight_play_pcm() -> None:
    entered_schedule = threading.Event()
    allow_schedule_return = threading.Event()
    events: list[str] = []
    running = {"value": True}

    class FakeEngine:
        def isRunning(self) -> bool:
            return running["value"]

        def stop(self) -> None:
            running["value"] = False
            events.append("engine_stop")

    class SlowSchedulePlayer:
        def __init__(self) -> None:
            self._playing = False

        def isPlaying(self) -> bool:
            return self._playing

        def play(self) -> None:
            self._playing = True
            events.append("play")

        def stop(self) -> None:
            self._playing = False

        def scheduleBuffer_completionCallbackType_completionHandler_(self, _buf, _ctype, _cb) -> None:
            events.append("schedule_enter")
            entered_schedule.set()
            assert allow_schedule_return.wait(timeout=2.0)
            events.append("schedule_exit")

    io = _make_fake_av_audio_engine_io(SlowSchedulePlayer())
    io._engine = FakeEngine()
    io._input_node = types.SimpleNamespace(removeTapOnBus_=lambda _bus: events.append("remove_tap"))
    io._tap_installed = True

    play_thread = threading.Thread(
        target=lambda: io.play_pcm(np.ones(240, dtype=np.float32), 24000)
    )
    play_thread.start()
    assert entered_schedule.wait(timeout=2.0)

    stop_cap_thread = threading.Thread(target=io.stop_capture)
    stop_cap_thread.start()
    stop_cap_thread.join(timeout=0.05)
    assert stop_cap_thread.is_alive()

    allow_schedule_return.set()
    play_thread.join(timeout=2.0)
    stop_cap_thread.join(timeout=2.0)
    assert not play_thread.is_alive()
    assert not stop_cap_thread.is_alive()
    # stop_capture ran only after schedule completed and saw _pending_buffers == 1, so engine stayed running.
    assert events == ["play", "schedule_enter", "schedule_exit", "remove_tap"]
    assert running["value"] is True
    assert io.is_playing() is True


def test_av_audio_engine_io_dispatches_tap_callback_off_audio_queue_thread() -> None:
    tap_block_holder: dict[str, object] = {}
    recorded: dict[str, int | bool] = {}
    callback_done = threading.Event()

    class FakeChannelData:
        def __init__(self, arr: np.ndarray) -> None:
            self._arr = arr

        def as_buffer(self, count: int) -> memoryview:
            return memoryview(self._arr[:count])

    class FakeInputBuffer:
        def __init__(self, arr: np.ndarray) -> None:
            self._arr = arr

        def frameLength(self) -> int:
            return int(self._arr.size)

        def floatChannelData(self):
            return (FakeChannelData(self._arr),)

    class FakeInputFormat:
        def sampleRate(self) -> float:
            return 16000.0

        def channelCount(self) -> int:
            return 1

        def isInterleaved(self) -> bool:
            return False

    class FakeInputNode:
        def outputFormatForBus_(self, _bus: int) -> FakeInputFormat:
            return FakeInputFormat()

        def installTapOnBus_bufferSize_format_block_(
            self, _bus: int, _size: int, _fmt: object, block: object
        ) -> None:
            tap_block_holder["block"] = block

        def removeTapOnBus_(self, _bus: int) -> None:
            tap_block_holder["removed"] = True

    class FakePlayer:
        def stop(self) -> None:
            recorded["stop_thread_id"] = threading.get_ident()

    io = _make_fake_av_audio_engine_io(FakePlayer())
    io._input_node = FakeInputNode()
    io._engine = types.SimpleNamespace(
        isRunning=lambda: True,
        prepare=lambda: None,
        startAndReturnError_=lambda _err: (True, None),
        stop=lambda: None,
    )

    def _on_frame(_frame: np.ndarray, _rms: float) -> None:
        recorded["on_frame_thread_id"] = threading.get_ident()
        io.stop_playback()
        callback_done.set()

    io.start_capture(_on_frame)
    worker_thread = io._capture_thread
    assert worker_thread is not None and worker_thread.is_alive()

    samples = np.full(512, 0.25, dtype=np.float32)

    def _invoke_tap() -> None:
        recorded["tap_thread_id"] = threading.get_ident()
        tap_block = tap_block_holder["block"]
        assert callable(tap_block)
        tap_block(FakeInputBuffer(samples), None)

    tap_thread = threading.Thread(target=_invoke_tap, name="fake-realtime-messenger")
    tap_thread.start()
    tap_thread.join(timeout=2.0)

    assert callback_done.wait(timeout=2.0)
    assert recorded["on_frame_thread_id"] != recorded["tap_thread_id"]
    assert recorded["stop_thread_id"] != recorded["tap_thread_id"]

    io.stop_capture()
    assert tap_block_holder.get("removed") is True
    assert not worker_thread.is_alive()
