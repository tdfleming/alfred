"""Full-duplex audio I/O with macOS AVAudioEngine VoiceProcessingIO hardware AEC."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

import numpy as np

logger = logging.getLogger(__name__)

CAPTURE_SAMPLE_RATE = 16000
DEFAULT_PLAYBACK_SAMPLE_RATE = 24000
_CAPTURE_BUFFER_FRAMES = 1024
_AV_CAPTURE_QUEUE_MAX = 64
_SD_CAPTURE_BLOCK_FRAMES = 512
_SD_PLAYBACK_SLICE_FRAMES = 1024
_MAX_LOWPASS_TAPS = 255
_MIN_LOWPASS_TAPS = 31

FrameCallback = Callable[[np.ndarray, float], None]


@runtime_checkable
class AudioIO(Protocol):
    """Protocol for full-duplex microphone capture and speaker playback."""

    aec_active: bool

    def start_capture(self, on_frame: FrameCallback) -> None: ...

    def stop_capture(self) -> None: ...

    def play_pcm(self, pcm_f32: np.ndarray, sample_rate: int) -> None: ...

    def stop_playback(self) -> None: ...

    def is_playing(self) -> bool: ...


def to_mono_f32(pcm: np.ndarray) -> np.ndarray:
    """Convert a 1D or (frames, channels) 2D numpy array to contiguous mono float32."""
    arr = np.asarray(pcm, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr.mean(axis=1, dtype=np.float32)
    elif arr.ndim != 1:
        raise ValueError(f"Expected 1D or 2D audio array, got shape {arr.shape}")
    return np.ascontiguousarray(arr, dtype=np.float32)


def compute_rms(pcm_f32: np.ndarray) -> float:
    """Compute root-mean-square energy of a PCM buffer."""
    arr = np.asarray(pcm_f32, dtype=np.float64).ravel()
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))


def _design_lowpass_fir(src_rate: int, dst_rate: int) -> np.ndarray:
    """Design a Blackman-windowed sinc low-pass FIR kernel for anti-aliased downsampling."""
    ratio = src_rate / dst_rate
    num_taps = min(_MAX_LOWPASS_TAPS, max(_MIN_LOWPASS_TAPS, int(round(20.0 * ratio)) | 1))
    cutoff = 0.42 / ratio  # normalized to src_rate (Nyquist = 0.5)
    n = np.arange(num_taps, dtype=np.float64) - (num_taps - 1) / 2.0
    kernel = np.sinc(2.0 * cutoff * n) * np.blackman(num_taps)
    kernel /= np.sum(kernel)
    return kernel.astype(np.float32)


class StreamResampler:
    """Stateful constant-step resampler with anti-aliasing low-pass FIR for streaming audio."""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError(f"Sample rates must be positive (got {src_rate} -> {dst_rate})")
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._step = src_rate / dst_rate
        self._kernel: np.ndarray | None = (
            _design_lowpass_fir(src_rate, dst_rate) if dst_rate < src_rate else None
        )
        self._filter_tail = (
            np.zeros(self._kernel.size - 1, dtype=np.float32)
            if self._kernel is not None
            else np.zeros(0, dtype=np.float32)
        )
        self._interp_buf = np.zeros(0, dtype=np.float32)
        self._pos = 0.0

    def reset(self) -> None:
        """Reset filter history and fractional sample phase."""
        if self._kernel is not None:
            self._filter_tail = np.zeros(self._kernel.size - 1, dtype=np.float32)
        self._interp_buf = np.zeros(0, dtype=np.float32)
        self._pos = 0.0

    def process(self, pcm_f32: np.ndarray) -> np.ndarray:
        """Resample the next contiguous chunk while preserving filter state and phase."""
        arr = to_mono_f32(pcm_f32)
        if arr.size == 0 or self.src_rate == self.dst_rate:
            return arr.copy()

        if self._kernel is not None:
            padded = np.concatenate((self._filter_tail, arr))
            filtered = np.convolve(padded, self._kernel, mode="valid").astype(np.float32, copy=False)
            self._filter_tail = padded[-(self._kernel.size - 1) :].copy()
        else:
            filtered = arr

        buf = np.concatenate((self._interp_buf, filtered)) if self._interp_buf.size else filtered
        max_idx = float(buf.size - 1)
        if self._pos > max_idx:
            drop = min(buf.size, int(np.floor(self._pos)))
            self._interp_buf = buf[drop:].copy() if drop < buf.size else np.zeros(0, dtype=np.float32)
            self._pos -= float(drop)
            return np.zeros(0, dtype=np.float32)

        count = int(np.floor((max_idx - self._pos) / self._step)) + 1
        positions = self._pos + np.arange(count, dtype=np.float64) * self._step
        src_idx = np.arange(buf.size, dtype=np.float64)
        out = np.ascontiguousarray(np.interp(positions, src_idx, buf), dtype=np.float32)

        next_pos = self._pos + float(count) * self._step
        drop = min(buf.size, int(np.floor(next_pos)))
        self._interp_buf = buf[drop:].copy() if drop < buf.size else np.zeros(0, dtype=np.float32)
        self._pos = next_pos - float(drop)
        return out


def resample_audio(pcm_f32: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample mono float32 PCM using constant-step indexing and low-pass filtering when downsampling."""
    arr = to_mono_f32(pcm_f32)
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError(f"Sample rates must be positive (got {src_rate} -> {dst_rate})")
    if arr.size == 0 or src_rate == dst_rate:
        return arr.copy()

    dst_len = max(1, int(round(arr.size * dst_rate / src_rate)))
    if arr.size == 1:
        return np.full(dst_len, arr[0], dtype=np.float32)

    if dst_rate < src_rate:
        kernel = _design_lowpass_fir(src_rate, dst_rate)
        half = (kernel.size - 1) // 2
        padded = np.pad(arr, (half, half), mode="edge")
        filtered = np.convolve(padded, kernel, mode="valid").astype(np.float32, copy=False)
    else:
        filtered = arr

    step = src_rate / dst_rate
    positions = np.arange(dst_len, dtype=np.float64) * step
    src_idx = np.arange(filtered.size, dtype=np.float64)
    return np.ascontiguousarray(np.interp(positions, src_idx, filtered), dtype=np.float32)


def _extract_buffer_mono_f32(pcm_buffer: Any, av_format: Any) -> np.ndarray:
    """Read an AVAudioPCMBuffer into a contiguous mono float32 numpy array."""
    frame_len = int(pcm_buffer.frameLength())
    channels = int(av_format.channelCount())
    if frame_len <= 0 or channels <= 0:
        return np.zeros(0, dtype=np.float32)

    channel_data = pcm_buffer.floatChannelData()
    if channel_data is None:
        raise RuntimeError("AVAudioPCMBuffer does not contain float32 PCM channel data")

    if bool(av_format.isInterleaved()):
        raw = np.frombuffer(
            channel_data[0].as_buffer(frame_len * channels),
            dtype=np.float32,
        )
        return np.ascontiguousarray(
            raw.reshape(frame_len, channels).mean(axis=1, dtype=np.float32),
            dtype=np.float32,
        )

    if channels == 1:
        raw = np.frombuffer(channel_data[0].as_buffer(frame_len), dtype=np.float32)
        return np.array(raw, dtype=np.float32, copy=True)

    acc = np.zeros(frame_len, dtype=np.float32)
    for ch in range(channels):
        acc += np.frombuffer(channel_data[ch].as_buffer(frame_len), dtype=np.float32)
    acc /= float(channels)
    return np.ascontiguousarray(acc, dtype=np.float32)


class AVAudioEngineIO:
    """Full-duplex audio I/O routed through a single AVAudioEngine with VoiceProcessingIO AEC."""

    def __init__(self) -> None:
        import AVFoundation  # type: ignore[import-not-found]

        self._av = AVFoundation
        self._engine = AVFoundation.AVAudioEngine.alloc().init()
        self._input_node = self._engine.inputNode()
        if self._input_node is None:
            raise RuntimeError("AVAudioEngine inputNode is unavailable")

        input_fmt = self._input_node.outputFormatForBus_(0)
        if input_fmt is None or input_fmt.sampleRate() <= 0 or input_fmt.channelCount() == 0:
            raise RuntimeError("No usable audio input device or microphone permission denied")

        result = self._input_node.setVoiceProcessingEnabled_error_(True, None)
        if isinstance(result, tuple):
            ok, err = result
        else:
            ok, err = bool(result), None
        if not ok:
            raise RuntimeError(f"Failed to enable VoiceProcessingIO AEC: {err}")

        mixer = self._engine.mainMixerNode()
        mixer_fmt = mixer.outputFormatForBus_(0)
        mixer_sr = float(mixer_fmt.sampleRate()) if mixer_fmt is not None else 0.0
        self._playback_sample_rate = (
            int(round(mixer_sr)) if mixer_sr > 0 else DEFAULT_PLAYBACK_SAMPLE_RATE
        )
        self._playback_format = AVFoundation.AVAudioFormat.alloc().initWithCommonFormat_sampleRate_channels_interleaved_(
            AVFoundation.AVAudioPCMFormatFloat32,
            float(self._playback_sample_rate),
            1,
            False,
        )

        self._player = AVFoundation.AVAudioPlayerNode.alloc().init()
        self._engine.attachNode_(self._player)
        self._engine.connect_to_format_(self._player, mixer, self._playback_format)

        self._lock = threading.Lock()
        self._player_lock = threading.Lock()
        self._tap_installed = False
        self._on_frame: FrameCallback | None = None
        self._capture_queue: queue.Queue[np.ndarray | None] | None = None
        self._capture_thread: threading.Thread | None = None
        self._pending_buffers = 0
        self._playback_generation = 0
        self.aec_active = True

    def _ensure_engine_started(self) -> None:
        if self._engine.isRunning():
            return
        self._engine.prepare()
        result = self._engine.startAndReturnError_(None)
        if isinstance(result, tuple):
            ok, err = result
        else:
            ok, err = bool(result), None
        if not ok:
            raise RuntimeError(f"Failed to start AVAudioEngine: {err}")

    def start_capture(self, on_frame: FrameCallback) -> None:
        with self._lock:
            if self._tap_installed:
                self._on_frame = on_frame
                return
            self._on_frame = on_frame
            input_fmt = self._input_node.outputFormatForBus_(0)
            if input_fmt is None or input_fmt.sampleRate() <= 0 or input_fmt.channelCount() == 0:
                raise RuntimeError("No usable audio input device or microphone permission denied")
            src_rate = int(round(float(input_fmt.sampleRate())))
            resampler = StreamResampler(src_rate, CAPTURE_SAMPLE_RATE)
            capture_queue: queue.Queue[np.ndarray | None] = queue.Queue(
                maxsize=_AV_CAPTURE_QUEUE_MAX
            )

            def _capture_worker() -> None:
                while True:
                    mono = capture_queue.get()
                    if mono is None:
                        break
                    cb = self._on_frame
                    if cb is None:
                        continue
                    try:
                        frame_16k = resampler.process(mono)
                        if frame_16k.size == 0:
                            continue
                        rms = compute_rms(frame_16k)
                        cb(frame_16k, rms)
                    except Exception:
                        logger.exception("Error inside AVAudioEngine capture worker callback")

            capture_thread = threading.Thread(
                target=_capture_worker,
                name="alfred-av-capture",
                daemon=True,
            )
            capture_thread.start()

            def _tap_block(pcm_buffer: Any, _when: Any) -> None:
                # Never call on_frame or AVAudioPlayerNode APIs on RealtimeMessenger.mServiceQueue:
                # barge-in invokes player.stop() which dispatch_syncs onto this same queue.
                try:
                    mono = _extract_buffer_mono_f32(pcm_buffer, input_fmt)
                    if mono.size == 0:
                        return
                    try:
                        capture_queue.put_nowait(mono)
                    except queue.Full:
                        try:
                            capture_queue.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            capture_queue.put_nowait(mono)
                        except queue.Full:
                            pass
                except Exception:
                    logger.exception("Error inside AVAudioEngine capture tap callback")

            self._capture_queue = capture_queue
            self._capture_thread = capture_thread
            self._input_node.installTapOnBus_bufferSize_format_block_(
                0,
                _CAPTURE_BUFFER_FRAMES,
                input_fmt,
                _tap_block,
            )
            self._tap_installed = True
            try:
                self._ensure_engine_started()
            except Exception:
                self._input_node.removeTapOnBus_(0)
                self._tap_installed = False
                self._on_frame = None
                self._capture_queue = None
                self._capture_thread = None
                _enqueue_sentinel(capture_queue)
                raise

    def stop_capture(self) -> None:
        with self._player_lock:
            with self._lock:
                if self._tap_installed:
                    self._input_node.removeTapOnBus_(0)
                    self._tap_installed = False
                self._on_frame = None
                capture_queue = getattr(self, "_capture_queue", None)
                capture_thread = getattr(self, "_capture_thread", None)
                self._capture_queue = None
                self._capture_thread = None
                if self._pending_buffers == 0 and self._engine.isRunning():
                    self._engine.stop()

        if capture_queue is not None:
            _enqueue_sentinel(capture_queue)
        if capture_thread is not None and capture_thread is not threading.current_thread():
            capture_thread.join(timeout=1.0)

    def play_pcm(self, pcm_f32: np.ndarray, sample_rate: int) -> None:
        mono = to_mono_f32(pcm_f32)
        if mono.size == 0:
            return
        resampled = resample_audio(mono, sample_rate, self._playback_sample_rate)
        frame_count = int(resampled.size)

        pcm_buf = self._av.AVAudioPCMBuffer.alloc().initWithPCMFormat_frameCapacity_(
            self._playback_format,
            frame_count,
        )
        if pcm_buf is None:
            raise RuntimeError("Failed to allocate AVAudioPCMBuffer")
        pcm_buf.setFrameLength_(frame_count)
        channel_data = pcm_buf.floatChannelData()
        dst = np.frombuffer(channel_data[0].as_buffer(frame_count), dtype=np.float32)
        dst[:] = resampled

        callback_type = getattr(
            self._av,
            "AVAudioPlayerNodeCompletionDataPlayedBack",
            2,
        )
        # Lock order is always _player_lock -> _lock; _on_complete only acquires _lock.
        with self._player_lock:
            with self._lock:
                self._ensure_engine_started()
                gen = self._playback_generation
                state = {"completed": False}

            if not self._player.isPlaying():
                self._player.play()

            def _on_complete(_callback_type: int) -> None:
                with self._lock:
                    state["completed"] = True
                    if gen == self._playback_generation and self._pending_buffers > 0:
                        self._pending_buffers -= 1

            self._player.scheduleBuffer_completionCallbackType_completionHandler_(
                pcm_buf,
                callback_type,
                _on_complete,
            )
            with self._lock:
                if gen == self._playback_generation and not state["completed"]:
                    self._pending_buffers += 1

    def stop_playback(self) -> None:
        with self._player_lock:
            with self._lock:
                self._playback_generation += 1
                self._pending_buffers = 0
            self._player.stop()

    def is_playing(self) -> bool:
        with self._lock:
            return self._pending_buffers > 0


class SoundDeviceAudioIO:
    """PortAudio fallback audio I/O without hardware acoustic echo cancellation."""

    def __init__(self, playback_sample_rate: int = DEFAULT_PLAYBACK_SAMPLE_RATE) -> None:
        self.aec_active = False
        self._playback_sample_rate = playback_sample_rate
        self._lock = threading.Lock()
        self._input_stream: Any = None
        self._output_stream: Any = None
        self._playback_queue: queue.Queue[tuple[int, np.ndarray]] = queue.Queue()
        self._playback_thread: threading.Thread | None = None
        self._playback_generation = 0
        self._pending_buffers = 0

    def start_capture(self, on_frame: FrameCallback) -> None:
        import sounddevice as sd

        with self._lock:
            if self._input_stream is not None:
                return

            def _callback(indata: np.ndarray, _frames: int, _time: Any, status: Any) -> None:
                if status:
                    logger.warning("SoundDevice input status: %s", status)
                try:
                    frame = to_mono_f32(indata).copy()
                    on_frame(frame, compute_rms(frame))
                except Exception:
                    logger.exception("Error inside SoundDevice capture callback")

            stream = sd.InputStream(
                samplerate=CAPTURE_SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=_SD_CAPTURE_BLOCK_FRAMES,
                callback=_callback,
            )
            stream.start()
            self._input_stream = stream

    def stop_capture(self) -> None:
        with self._lock:
            stream = self._input_stream
            self._input_stream = None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def _ensure_playback_thread(self) -> None:
        if self._playback_thread is not None and self._playback_thread.is_alive():
            return
        thread = threading.Thread(target=self._playback_loop, name="alfred-sd-playback", daemon=True)
        self._playback_thread = thread
        thread.start()

    def _playback_loop(self) -> None:
        import sounddevice as sd

        while True:
            gen, pcm = self._playback_queue.get()
            stream: Any = None
            try:
                with self._lock:
                    if gen != self._playback_generation:
                        continue
                    stream = sd.OutputStream(
                        samplerate=self._playback_sample_rate,
                        channels=1,
                        dtype="float32",
                    )
                    stream.start()
                    self._output_stream = stream

                offset = 0
                total = int(pcm.size)
                while offset < total:
                    with self._lock:
                        if gen != self._playback_generation:
                            break
                    end = min(total, offset + _SD_PLAYBACK_SLICE_FRAMES)
                    stream.write(pcm[offset:end].reshape(-1, 1))
                    offset = end
            except Exception:
                logger.exception("Error during SoundDevice playback")
            finally:
                with self._lock:
                    if self._output_stream is stream:
                        self._output_stream = None
                    if gen == self._playback_generation and self._pending_buffers > 0:
                        self._pending_buffers -= 1
                if stream is not None:
                    try:
                        stream.stop()
                    except Exception:
                        pass
                    try:
                        stream.close()
                    except Exception:
                        pass

    def play_pcm(self, pcm_f32: np.ndarray, sample_rate: int) -> None:
        mono = to_mono_f32(pcm_f32)
        if mono.size == 0:
            return
        resampled = resample_audio(mono, sample_rate, self._playback_sample_rate)
        with self._lock:
            self._pending_buffers += 1
            gen = self._playback_generation
            self._playback_queue.put((gen, resampled))
            self._ensure_playback_thread()

    def stop_playback(self) -> None:
        with self._lock:
            self._playback_generation += 1
            self._pending_buffers = 0
            stream = self._output_stream
            while True:
                try:
                    self._playback_queue.get_nowait()
                except queue.Empty:
                    break
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                logger.debug("Ignoring SoundDevice abort error", exc_info=True)

    def is_playing(self) -> bool:
        with self._lock:
            return self._pending_buffers > 0


def _enqueue_sentinel(capture_queue: queue.Queue[np.ndarray | None]) -> None:
    try:
        capture_queue.put_nowait(None)
    except queue.Full:
        try:
            capture_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            capture_queue.put_nowait(None)
        except queue.Full:
            pass


def create_audio_io() -> AudioIO:
    """Create hardware-AEC AVAudioEngineIO, falling back to SoundDeviceAudioIO on failure."""
    try:
        return AVAudioEngineIO()
    except Exception as exc:
        logger.warning(
            "AVAudioEngine VoiceProcessingIO unavailable (%s); "
            "falling back to SoundDeviceAudioIO without hardware AEC.",
            exc,
        )
        return SoundDeviceAudioIO()
