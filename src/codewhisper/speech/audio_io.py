"""PCM-owned interruptible audio I/O, WAV helpers, chimes, and RDP-resilient device manager."""

from __future__ import annotations

import collections
import io
import logging
import math
import queue
import struct
import threading
import time
import wave
from typing import Any

import numpy as np
import sounddevice as sd

from codewhisper.config import AudioSettings

logger = logging.getLogger(__name__)


def pcm_to_wav(pcm_int16: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a RIFF/WAV container."""
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    if channels <= 0:
        raise ValueError(f"channels must be positive, got {channels}")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit signed PCM
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_int16)
    return buf.getvalue()


def wav_to_pcm(wav_bytes: bytes) -> tuple[bytes, int, int]:
    """Extract raw 16-bit PCM bytes, sample rate, and channel count from WAV bytes.

    If the WAV uses 8-bit unsigned or 32-bit signed PCM, converts it to 16-bit signed PCM.
    """
    buf = io.BytesIO(wav_bytes)
    with wave.open(buf, "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        raw_frames = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        return raw_frames, sample_rate, channels

    if sampwidth == 1:
        # 8-bit WAV is unsigned [0, 255]; center around 0 and scale to int16.
        arr_u8 = np.frombuffer(raw_frames, dtype=np.uint8).astype(np.int16)
        arr_i16 = (arr_u8 - 128) * 256
        return arr_i16.astype("<i2").tobytes(), sample_rate, channels

    if sampwidth == 4:
        arr_i32 = np.frombuffer(raw_frames, dtype="<i4")
        arr_i16 = (arr_i32 >> 16).astype("<i2")
        return arr_i16.tobytes(), sample_rate, channels

    raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")


def resample_pcm_16k_mono(pcm_int16: bytes, sample_rate: int, channels: int) -> bytes:
    """Convert arbitrary sample-rate / multi-channel int16 PCM to 16 kHz mono int16 PCM."""
    if not pcm_int16:
        return b""
    samples = np.frombuffer(pcm_int16, dtype="<i2")
    if channels > 1:
        usable = (len(samples) // channels) * channels
        samples = samples[:usable].reshape(-1, channels).mean(axis=1)
    else:
        samples = samples.astype(np.float64)

    if sample_rate == 16000:
        return np.clip(np.round(samples), -32768, 32767).astype("<i2").tobytes()

    if len(samples) == 0:
        return b""

    target_len = max(1, int(round(len(samples) * (16000.0 / float(sample_rate)))))
    src_idx = np.linspace(0.0, len(samples) - 1, num=target_len, dtype=np.float64)
    resampled = np.interp(src_idx, np.arange(len(samples), dtype=np.float64), samples)
    return np.clip(np.round(resampled), -32768, 32767).astype("<i2").tobytes()


def generate_chime_wav(
    freq_hz: float = 880.0,
    duration_ms: int = 85,
    sample_rate: int = 16000,
    volume: float = 0.18,
) -> bytes:
    """Generate a short, pleasant sine-wave chime WAV with smooth fade-in/fade-out envelope."""
    num_frames = max(1, int(round(sample_rate * (duration_ms / 1000.0))))
    amp = max(0.0, min(1.0, volume)) * 32767.0
    fade_frames = max(1, min(num_frames // 4, int(round(sample_rate * 0.012))))

    samples = bytearray(num_frames * 2)
    two_pi_f = 2.0 * math.pi * freq_hz
    for i in range(num_frames):
        env = 1.0
        if i < fade_frames:
            env = 0.5 * (1.0 - math.cos(math.pi * i / fade_frames))
        elif i >= num_frames - fade_frames:
            rem = num_frames - 1 - i
            env = 0.5 * (1.0 - math.cos(math.pi * rem / fade_frames))
        val = int(round(amp * env * math.sin(two_pi_f * (i / sample_rate))))
        val = max(-32768, min(32767, val))
        struct.pack_into("<h", samples, i * 2, val)

    return pcm_to_wav(bytes(samples), sample_rate=sample_rate, channels=1)


def _rms_int16(frame: np.ndarray) -> float:
    """Compute normalized RMS energy in [0.0, 1.0] for an int16 PCM array."""
    if frame.size == 0:
        return 0.0
    floats = frame.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(floats * floats)))


class AudioDeviceManager:
    """Manages local/RDP audio devices with PortAudio recovery and <50ms interruption."""

    def __init__(self) -> None:
        # Single re-entrant I/O lock ensures PortAudio re-init (`_terminate`/`_initialize`)
        # can never execute concurrently with an active InputStream, OutputStream, or device query.
        self._io_lock = threading.RLock()
        self._mic_lock = threading.Lock()
        self._persistent_in_stream: Any = None
        self._persistent_in_rate: int = 0
        self._persistent_in_channels: int = 0
        self._persistent_in_block: int = 0
        self._active_mic_queue: queue.SimpleQueue[tuple[float, bytes]] | None = None
        self._mic_last_used_ts: float = 0.0
        self._mic_idle_timer: threading.Timer | None = None
        self._mic_idle_retry_sec: float = 2.0

    def _cancel_mic_idle_timer_locked(self) -> None:
        timer = self._mic_idle_timer
        self._mic_idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _on_persistent_input(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: Any,
        status: Any,
    ) -> None:
        _ = frames, time_info, status
        q = self._active_mic_queue
        if q is None:
            return
        try:
            chunk_ts = time.monotonic()
            chunk = np.ascontiguousarray(indata, dtype="<i2").tobytes()
            q.put_nowait((chunk_ts, chunk))
        except Exception:
            pass

    def _close_persistent_mic_locked(self) -> None:
        """Close the persistent warm InputStream (caller holds `self._io_lock`)."""
        with self._mic_lock:
            self._cancel_mic_idle_timer_locked()
            self._active_mic_queue = None
        stream = self._persistent_in_stream
        self._persistent_in_stream = None
        self._persistent_in_rate = 0
        self._persistent_in_channels = 0
        self._persistent_in_block = 0
        if stream is not None:
            self._close_stream_abort(stream)

    def _close_idle_persistent_mic(self) -> None:
        """Idle timer callback: release the warm mic if no active reader is attached."""
        current = threading.current_thread()
        is_timer_cb = isinstance(current, threading.Timer)
        acquired = self._io_lock.acquire(blocking=False)
        if not acquired:
            # _io_lock is temporarily held by a non-mic operation (e.g. playback or device query);
            # re-arm a short retry timer so idle warm-mic cleanup is never silently abandoned.
            with self._mic_lock:
                if is_timer_cb and self._mic_idle_timer is not None and self._mic_idle_timer is not current:
                    return
                self._cancel_mic_idle_timer_locked()
                if self._active_mic_queue is None and self._persistent_in_stream is not None:
                    delay = max(0.05, float(self._mic_idle_retry_sec))
                    timer = threading.Timer(delay, self._close_idle_persistent_mic)
                    timer.daemon = True
                    self._mic_idle_timer = timer
                    timer.start()
            return
        try:
            with self._mic_lock:
                if is_timer_cb and self._mic_idle_timer is not None and self._mic_idle_timer is not current:
                    return
                if self._active_mic_queue is not None:
                    return
                self._mic_idle_timer = None
            self._close_persistent_mic_locked()
        finally:
            self._io_lock.release()

    def _acquire_mic_queue(
        self,
        sample_rate: int,
        channels: int,
        blocksize: int,
        cfg: AudioSettings,
    ) -> tuple[queue.SimpleQueue[tuple[float, bytes]], Any]:
        """Return `(audio_q, owned_stream)` for callback-driven mic capture.

        When `cfg.persistent_mic=True`, reuses or opens the warm persistent `InputStream`
        and returns `owned_stream=None` (so caller detaches rather than tearing down PortAudio).
        When `cfg.persistent_mic=False`, opens a per-call callback `InputStream` and returns it
        as `owned_stream` for immediate close on release.
        """
        audio_q: queue.SimpleQueue[tuple[float, bytes]] = queue.SimpleQueue()
        if cfg.persistent_mic:
            stream = self._persistent_in_stream
            matches_params = (
                stream is not None
                and self._persistent_in_rate == sample_rate
                and self._persistent_in_channels == channels
                and self._persistent_in_block == blocksize
                and bool(getattr(stream, "active", True))
            )
            if matches_params:
                with self._mic_lock:
                    self._cancel_mic_idle_timer_locked()
                    self._active_mic_queue = audio_q
                    self._mic_last_used_ts = time.monotonic()
                return audio_q, None

            self._close_persistent_mic_locked()
            new_stream: Any = None
            try:
                with self._mic_lock:
                    self._cancel_mic_idle_timer_locked()
                    self._active_mic_queue = audio_q
                    self._mic_last_used_ts = time.monotonic()
                new_stream = sd.InputStream(
                    samplerate=sample_rate,
                    channels=channels,
                    dtype="int16",
                    blocksize=blocksize,
                    latency="low",
                    callback=self._on_persistent_input,
                )
                new_stream.start()
                self._persistent_in_stream = new_stream
                self._persistent_in_rate = sample_rate
                self._persistent_in_channels = channels
                self._persistent_in_block = blocksize
                return audio_q, None
            except Exception:
                with self._mic_lock:
                    if self._active_mic_queue is audio_q:
                        self._active_mic_queue = None
                self._close_stream_abort(new_stream)
                raise

        def _on_input(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
            _ = frames, time_info, status
            try:
                chunk_ts = time.monotonic()
                chunk = np.ascontiguousarray(indata, dtype="<i2").tobytes()
                audio_q.put_nowait((chunk_ts, chunk))
            except Exception:
                pass

        in_stream: Any = None
        try:
            in_stream = sd.InputStream(
                samplerate=sample_rate,
                channels=channels,
                dtype="int16",
                blocksize=blocksize,
                latency="low",
                callback=_on_input,
            )
            in_stream.start()
            return audio_q, in_stream
        except Exception:
            self._close_stream_abort(in_stream)
            raise

    def _release_mic_queue(
        self,
        audio_q: queue.SimpleQueue[tuple[float, bytes]] | None,
        owned_stream: Any,
        idle_sec: float,
    ) -> None:
        """Detach active queue subscriber; abort per-call stream or arm idle timer for warm mic."""
        with self._mic_lock:
            if audio_q is None or self._active_mic_queue is audio_q:
                self._active_mic_queue = None
            self._mic_last_used_ts = time.monotonic()
            if owned_stream is None and self._persistent_in_stream is not None:
                self._cancel_mic_idle_timer_locked()
                delay = max(0.05, float(idle_sec))
                timer = threading.Timer(delay, self._close_idle_persistent_mic)
                timer.daemon = True
                self._mic_idle_timer = timer
                timer.start()
        if owned_stream is not None:
            self._close_stream_abort(owned_stream)

    def close(self) -> None:
        """Immediately stop and close any persistent warm microphone stream and cancel timers."""
        with self._io_lock:
            self._close_persistent_mic_locked()

    def shutdown(self) -> None:
        """Alias for `close()` used during Voice Hub shutdown."""
        self.close()

    def _reinitialize_portaudio(self) -> None:
        """Re-initialize PortAudio so newly reattached RDP Remote Audio devices are discovered."""
        with self._io_lock:
            logger.warning("Re-initializing PortAudio after audio device error")
            self._close_persistent_mic_locked()
            try:
                sd._terminate()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                logger.debug("PortAudio terminate ignored error: %s", exc)
            try:
                sd._initialize()
            except Exception as exc:
                logger.error("PortAudio re-initialize failed: %s", exc)
                raise

    def list_devices(self) -> dict[str, Any]:
        """List available input and output devices cleanly without crashing when headless."""
        with self._io_lock:
            for attempt in range(2):
                try:
                    devices = sd.query_devices()
                    default_in, default_out = sd.default.device
                    inputs: list[dict[str, Any]] = []
                    outputs: list[dict[str, Any]] = []
                    for idx, dev in enumerate(devices):
                        info = {
                            "index": idx,
                            "name": str(dev.get("name", "")),
                            "hostapi": int(dev.get("hostapi", -1)),
                            "default_samplerate": float(dev.get("default_samplerate", 0.0)),
                            "max_input_channels": int(dev.get("max_input_channels", 0)),
                            "max_output_channels": int(dev.get("max_output_channels", 0)),
                        }
                        if info["max_input_channels"] > 0:
                            inputs.append(info)
                        if info["max_output_channels"] > 0:
                            outputs.append(info)
                    return {
                        "ok": True,
                        "default_input": default_in,
                        "default_output": default_out,
                        "inputs": inputs,
                        "outputs": outputs,
                    }
                except sd.PortAudioError as exc:
                    if attempt == 0:
                        try:
                            self._reinitialize_portaudio()
                            continue
                        except Exception:
                            pass
                    logger.warning("Audio device query failed: %s", exc)
                    return {"ok": False, "error": str(exc), "inputs": [], "outputs": []}
                except Exception as exc:
                    logger.warning("Unexpected error listing audio devices: %s", exc)
                    return {"ok": False, "error": str(exc), "inputs": [], "outputs": []}

            return {"ok": False, "error": "PortAudio unavailable", "inputs": [], "outputs": []}

    def _resolve_output_channels(self, wav_channels: int) -> int:
        """Pick an output channel count compatible with the default playback device."""
        try:
            dev_info = sd.query_devices(kind="output")
            max_ch = int(dev_info.get("max_output_channels", wav_channels))
            if max_ch >= wav_channels:
                return wav_channels
            if max_ch >= 1:
                return max_ch
        except Exception:
            pass
        return max(1, wav_channels)

    def _prepare_playback_array(
        self,
        pcm_bytes: bytes,
        wav_channels: int,
        target_channels: int,
    ) -> np.ndarray:
        """Convert int16 PCM bytes to a 2D (frames, target_channels) int16 numpy array."""
        raw = np.frombuffer(pcm_bytes, dtype="<i2")
        usable = (len(raw) // wav_channels) * wav_channels
        if usable == 0:
            return np.zeros((0, target_channels), dtype="<i2")
        frames = raw[:usable].reshape(-1, wav_channels)

        if wav_channels == target_channels:
            return np.ascontiguousarray(frames, dtype="<i2")
        if wav_channels == 1 and target_channels == 2:
            return np.ascontiguousarray(np.repeat(frames, 2, axis=1), dtype="<i2")
        if wav_channels > 1 and target_channels == 1:
            mono = np.round(frames.mean(axis=1)).clip(-32768, 32767).astype("<i2")
            return np.ascontiguousarray(mono.reshape(-1, 1), dtype="<i2")
        if wav_channels < target_channels:
            pad = np.zeros((frames.shape[0], target_channels - wav_channels), dtype="<i2")
            return np.ascontiguousarray(np.hstack([frames, pad]), dtype="<i2")
        return np.ascontiguousarray(frames[:, :target_channels], dtype="<i2")

    def play_wav_interruptible(
        self,
        wav_bytes: bytes,
        stop_event: threading.Event,
        chunk_ms: int = 30,
    ) -> bool:
        """Play WAV audio in small frames, checking `stop_event` between every frame.

        Returns True if playback finished completely, False if interrupted by `stop_event`.
        """
        if stop_event.is_set():
            return False

        pcm_bytes, sample_rate, wav_channels = wav_to_pcm(wav_bytes)
        if not pcm_bytes:
            return True

        chunk_ms = max(10, min(100, int(chunk_ms)))
        chunk_frames = max(1, int(round(sample_rate * (chunk_ms / 1000.0))))

        with self._io_lock:
            for attempt in range(2):
                if stop_event.is_set():
                    return False

                target_channels = self._resolve_output_channels(wav_channels)
                audio_arr = self._prepare_playback_array(pcm_bytes, wav_channels, target_channels)
                total_frames = audio_arr.shape[0]
                if total_frames == 0:
                    return True

                try:
                    stream = sd.OutputStream(
                        samplerate=sample_rate,
                        channels=target_channels,
                        dtype="int16",
                        blocksize=chunk_frames,
                        latency="low",
                    )
                    with stream:
                        offset = 0
                        while offset < total_frames:
                            if stop_event.is_set():
                                try:
                                    stream.abort()
                                except Exception:
                                    pass
                                return False
                            end = min(offset + chunk_frames, total_frames)
                            stream.write(audio_arr[offset:end])
                            offset = end
                        if stop_event.is_set():
                            try:
                                stream.abort()
                            except Exception:
                                pass
                            return False
                    return True
                except sd.PortAudioError as exc:
                    if attempt == 0:
                        logger.warning("Playback PortAudioError (%s); re-initializing and retrying once", exc)
                        self._reinitialize_portaudio()
                        continue
                    logger.error("Playback failed after PortAudio re-init: %s", exc)
                    raise

        return False

    @staticmethod
    def _close_stream_abort(stream: Any) -> None:
        """Immediately abort and close a PortAudio stream without blocking."""
        if stream is None:
            return
        try:
            stream.abort()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    @staticmethod
    def _close_stream_clean(stream: Any) -> None:
        """Cleanly stop and close a PortAudio stream."""
        if stream is None:
            return
        try:
            stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    def play_wav_with_barge_in(
        self,
        wav_bytes: bytes,
        stop_event: threading.Event,
        cfg: AudioSettings,
    ) -> tuple[bool, bytes | None]:
        """Play WAV audio while monitoring the microphone in callback mode for voice barge-in.

        Supports three effective modes via `cfg.barge_in_enabled` and `cfg.barge_in_mode`:
          - `"off"` (or `barge_in_enabled=False`): delegates to `play_wav_interruptible`.
          - `"always"`: fixed-threshold voice barge-in (headphones / hardware AEC).
          - `"auto"` (default): compares recent playback output RMS against microphone RMS
            during the grace window (or initial audible post-grace callbacks for slow-starting
            MME/RDP devices) and suppresses voice barge-in for the utterance if acoustic
            speaker echo is detected.

        Single-threaded stream ownership inside `self._io_lock` — no blocking `InputStream.read()`
        background thread is spawned. Callback pushes raw int16 PCM bytes into a `SimpleQueue`
        non-blockingly.

        Returns:
            `(True, None)` when playback finishes cleanly without barge-in,
            `(False, wav_bytes)` when user voice barge-in cuts playback and captures a complete utterance,
            `(False, None)` when preempted externally via `stop_event`.
        """
        effective_mode = "off" if (not cfg.barge_in_enabled or cfg.barge_in_mode == "off") else cfg.barge_in_mode
        if effective_mode == "off" or stop_event.is_set():
            completed = self.play_wav_interruptible(wav_bytes, stop_event, chunk_ms=cfg.chunk_ms)
            return completed, None

        pcm_bytes, sample_rate, wav_channels = wav_to_pcm(wav_bytes)
        if not pcm_bytes:
            return True, None

        chunk_ms = max(10, min(100, int(cfg.chunk_ms)))
        out_chunk_frames = max(1, int(round(sample_rate * (chunk_ms / 1000.0))))

        in_sample_rate = cfg.sample_rate
        in_channels = cfg.channels
        in_chunk_frames = max(1, int(round(in_sample_rate * (chunk_ms / 1000.0))))
        pre_roll_chunks = max(1, int(math.ceil(cfg.pre_roll_ms / float(chunk_ms))))
        grace_sec = max(0.0, float(cfg.barge_in_grace_ms) / 1000.0)
        required_consecutive = max(1, int(cfg.barge_in_consecutive_chunks))
        barge_threshold = float(cfg.barge_in_energy_threshold)
        vad_threshold = float(cfg.vad_energy_threshold)
        echo_ratio_threshold = float(cfg.barge_in_echo_ratio_threshold)
        echo_calib_chunks = max(2, int(cfg.barge_in_echo_calib_chunks))
        audible_out_rms_floor = 0.015

        with self._io_lock:
            for attempt in range(2):
                if stop_event.is_set():
                    return False, None

                target_channels = self._resolve_output_channels(wav_channels)
                audio_arr = self._prepare_playback_array(pcm_bytes, wav_channels, target_channels)
                total_frames = audio_arr.shape[0]
                if total_frames == 0:
                    return True, None

                audio_q: queue.SimpleQueue[tuple[float, bytes]] | None = None
                pre_roll: collections.deque[bytes] = collections.deque(maxlen=pre_roll_chunks)
                trigger_chunks: list[bytes] = []
                consecutive_loud = 0

                recent_out_rms: collections.deque[float] = collections.deque(maxlen=12)
                calib_samples: list[tuple[float, float]] = []
                grace_calib_count = 0
                echo_calibrated = effective_mode != "auto"
                echo_suppressed = False
                effective_threshold = barge_threshold

                out_stream: Any = None
                owned_in_stream: Any = None
                mic_attached = False
                try:
                    out_stream = sd.OutputStream(
                        samplerate=sample_rate,
                        channels=target_channels,
                        dtype="int16",
                        blocksize=out_chunk_frames,
                        latency="low",
                    )
                    out_stream.start()
                except sd.PortAudioError as exc:
                    self._close_stream_abort(out_stream)
                    out_stream = None
                    if attempt == 0:
                        logger.warning(
                            "Barge-in output PortAudioError (%s); re-initializing and retrying once",
                            exc,
                        )
                        self._reinitialize_portaudio()
                        continue
                    logger.error("Barge-in playback failed after PortAudio re-init: %s", exc)
                    raise

                # Acquire warm persistent (or per-call) callback InputStream inside nested try/except
                # so duplex driver quirks degrade gracefully to output-only playback without failing TTS.
                try:
                    audio_q, owned_in_stream = self._acquire_mic_queue(
                        in_sample_rate,
                        in_channels,
                        in_chunk_frames,
                        cfg,
                    )
                    mic_attached = True
                except Exception as exc:
                    logger.warning(
                        "Barge-in InputStream failed to open (%s); continuing output-only playback",
                        exc,
                    )
                    audio_q = None
                    owned_in_stream = None
                    mic_attached = False

                playback_start_ts = time.monotonic()
                barged_in = False
                speech_start_ts = 0.0
                last_speech_ts = 0.0
                captured_chunks: list[bytes] = []

                def _detach_mic() -> None:
                    nonlocal mic_attached, owned_in_stream
                    if mic_attached:
                        self._release_mic_queue(audio_q, owned_in_stream, cfg.persistent_mic_idle_sec)
                        owned_in_stream = None
                        mic_attached = False

                def _finalize_echo_calibration() -> None:
                    nonlocal echo_calibrated, echo_suppressed, effective_threshold
                    echo_calibrated = True
                    if not calib_samples:
                        effective_threshold = barge_threshold
                        return
                    # Evaluate the tail window of the most recent `echo_calib_chunks` audible
                    # chunks so early pre-echo room silence (before acoustic/RDP round-trip
                    # reaches the mic) cannot dilute late-grace speaker echo.
                    eval_samples = calib_samples[-echo_calib_chunks:]
                    median_mic = float(np.median([m for m, _ in eval_samples]))
                    median_ratio = float(np.median([r for _, r in eval_samples]))
                    if (
                        median_mic >= barge_threshold * 0.7
                        and median_ratio >= echo_ratio_threshold
                    ):
                        echo_suppressed = True
                        logger.info(
                            "Acoustic echo detected during playback (median_mic=%.4f, ratio=%.2f); "
                            "auto-suppressing voice barge-in for this utterance",
                            median_mic,
                            median_ratio,
                        )
                        _detach_mic()
                    else:
                        effective_threshold = max(barge_threshold, median_mic * 2.5)

                def _drain_pending_input() -> bool:
                    nonlocal consecutive_loud, speech_start_ts, last_speech_ts
                    nonlocal grace_calib_count, echo_calibrated, effective_threshold
                    if not mic_attached or audio_q is None or echo_suppressed:
                        return False
                    while True:
                        try:
                            chunk_ts, raw_chunk = audio_q.get_nowait()
                        except queue.Empty:
                            return False

                        arr = np.frombuffer(raw_chunk, dtype="<i2")
                        rms = _rms_int16(arr)
                        ref_out_rms = max(recent_out_rms) if recent_out_rms else 0.0

                        if (chunk_ts - playback_start_ts) < grace_sec:
                            pre_roll.append(raw_chunk)
                            consecutive_loud = 0
                            trigger_chunks.clear()
                            if effective_mode == "auto" and not echo_calibrated and ref_out_rms >= audible_out_rms_floor:
                                calib_samples.append((rms, rms / max(ref_out_rms, 1e-4)))
                                grace_calib_count += 1
                            continue

                        if effective_mode == "auto" and not echo_calibrated:
                            if grace_calib_count >= min(2, echo_calib_chunks):
                                _finalize_echo_calibration()
                                if echo_suppressed:
                                    return False
                            elif ref_out_rms >= audible_out_rms_floor:
                                # Post-grace calibration (~90ms on the first audible callbacks when
                                # grace had <2 audible samples, e.g. slow-starting MME RDP input or
                                # WAV leading silence): collect up to `echo_calib_chunks` audible
                                # callbacks, exiting early once a majority are clearly non-echo so
                                # immediate headphone speech is never consumed by calibration.
                                calib_samples.append((rms, rms / max(ref_out_rms, 1e-4)))
                                pre_roll.append(raw_chunk)
                                consecutive_loud = 0
                                trigger_chunks.clear()
                                majority = (echo_calib_chunks // 2) + 1
                                mic_low_count = sum(1 for m, _ in calib_samples if m < barge_threshold * 0.7)
                                ratio_low_count = sum(1 for _, r in calib_samples if r < echo_ratio_threshold)
                                if (
                                    len(calib_samples) >= echo_calib_chunks
                                    or mic_low_count >= majority
                                    or ratio_low_count >= majority
                                ):
                                    _finalize_echo_calibration()
                                    if echo_suppressed:
                                        return False
                                continue
                            # While playback is still below `audible_out_rms_floor` (e.g. leading
                            # TTS silence), keep echo calibration armed and evaluate this chunk
                            # normally against `effective_threshold` so barge-in still works.

                        if rms >= effective_threshold:
                            consecutive_loud += 1
                            trigger_chunks.append(raw_chunk)
                            if consecutive_loud >= required_consecutive:
                                # Seed captured_chunks cleanly without duplicating triggering chunks.
                                captured_chunks.extend(pre_roll)
                                captured_chunks.extend(trigger_chunks)
                                pre_roll.clear()
                                trigger_chunks.clear()
                                speech_start_ts = chunk_ts
                                last_speech_ts = chunk_ts
                                return True
                        else:
                            if trigger_chunks:
                                for tc in trigger_chunks:
                                    pre_roll.append(tc)
                                trigger_chunks.clear()
                            pre_roll.append(raw_chunk)
                            consecutive_loud = 0

                try:
                    offset = 0
                    while offset < total_frames:
                        if stop_event.is_set():
                            self._close_stream_abort(out_stream)
                            out_stream = None
                            _detach_mic()
                            return False, None

                        if _drain_pending_input():
                            barged_in = True
                            break

                        end = min(offset + out_chunk_frames, total_frames)
                        out_chunk = audio_arr[offset:end]
                        recent_out_rms.append(_rms_int16(out_chunk))
                        out_stream.write(out_chunk)
                        offset = end

                        if stop_event.is_set():
                            self._close_stream_abort(out_stream)
                            out_stream = None
                            _detach_mic()
                            return False, None

                        if _drain_pending_input():
                            barged_in = True
                            break

                    if not barged_in:
                        if stop_event.is_set():
                            self._close_stream_abort(out_stream)
                            out_stream = None
                            _detach_mic()
                            return False, None
                        # Playback finished normally without barge-in: detach mic cleanly
                        # (keeping warm persistent mic alive when `persistent_mic=True`, or
                        # aborting per-call stream immediately when `persistent_mic=False`).
                        self._close_stream_clean(out_stream)
                        out_stream = None
                        _detach_mic()
                        return True, None

                    # Barge-in triggered: immediately cut TTS speaker playback (<50ms).
                    self._close_stream_abort(out_stream)
                    out_stream = None

                    # Continue capturing the interrupting utterance from the already-open callback queue.
                    assert audio_q is not None
                    while True:
                        if stop_event.is_set():
                            captured_chunks.clear()
                            _detach_mic()
                            return False, None

                        try:
                            chunk_ts, raw_chunk = audio_q.get(timeout=0.03)
                        except queue.Empty:
                            now = time.monotonic()
                            if (now - last_speech_ts) >= cfg.silence_timeout_sec:
                                break
                            if (now - speech_start_ts) >= cfg.max_utterance_sec:
                                break
                            continue

                        if stop_event.is_set():
                            captured_chunks.clear()
                            _detach_mic()
                            return False, None

                        now = max(chunk_ts, time.monotonic())
                        captured_chunks.append(raw_chunk)
                        arr = np.frombuffer(raw_chunk, dtype="<i2")
                        if _rms_int16(arr) >= vad_threshold:
                            last_speech_ts = max(last_speech_ts, chunk_ts)

                        if (now - last_speech_ts) >= cfg.silence_timeout_sec:
                            break
                        if (now - speech_start_ts) >= cfg.max_utterance_sec:
                            break

                    _detach_mic()

                    if stop_event.is_set() or not captured_chunks:
                        return False, None

                    pcm = b"".join(captured_chunks)
                    if in_sample_rate != 16000 or in_channels != 1:
                        pcm = resample_pcm_16k_mono(pcm, sample_rate=in_sample_rate, channels=in_channels)
                        wav_out = pcm_to_wav(pcm, sample_rate=16000, channels=1)
                    else:
                        wav_out = pcm_to_wav(pcm, sample_rate=in_sample_rate, channels=in_channels)
                    return False, wav_out

                except sd.PortAudioError as exc:
                    _detach_mic()
                    self._close_stream_abort(out_stream)
                    out_stream = None
                    if attempt == 0:
                        logger.warning(
                            "Barge-in playback PortAudioError (%s); re-initializing and retrying once",
                            exc,
                        )
                        self._reinitialize_portaudio()
                        continue
                    logger.error("Barge-in playback failed after PortAudio re-init: %s", exc)
                    raise
                finally:
                    if out_stream is not None:
                        self._close_stream_abort(out_stream)
                    if mic_attached:
                        _detach_mic()

        return False, None

    def record_utterance(
        self,
        stop_event: threading.Event,
        cfg: AudioSettings,
    ) -> tuple[bytes | None, str]:
        """Record one spoken utterance as 16 kHz / 16-bit / mono WAV using RMS energy VAD.

        Checks `stop_event` on every frame; if interrupted mid-capture, discards partial audio
        immediately and returns `(None, "interrupted")`.

        Returns:
            `(wav_bytes, "ok")` when speech is captured,
            `(None, "silence")` on no-speech timeout,
            `(None, "interrupted")` when canceled via `stop_event`,
            `(None, "error:<msg>")` on audio device failure.
        """
        if stop_event.is_set():
            return None, "interrupted"

        sample_rate = cfg.sample_rate
        channels = cfg.channels
        chunk_ms = max(10, min(100, int(cfg.chunk_ms)))
        chunk_frames = max(1, int(round(sample_rate * (chunk_ms / 1000.0))))
        pre_roll_chunks = max(1, int(math.ceil(cfg.pre_roll_ms / float(chunk_ms))))

        with self._io_lock:
            for attempt in range(2):
                if stop_event.is_set():
                    return None, "interrupted"

                pre_roll: collections.deque[bytes] = collections.deque(maxlen=pre_roll_chunks)
                captured_chunks: list[bytes] = []
                speech_started = False
                start_ts = time.monotonic()
                speech_start_ts = 0.0
                last_speech_ts = 0.0

                try:
                    if cfg.persistent_mic:
                        audio_q: queue.SimpleQueue[tuple[float, bytes]] | None = None
                        owned_stream: Any = None
                        try:
                            audio_q, owned_stream = self._acquire_mic_queue(
                                sample_rate,
                                channels,
                                chunk_frames,
                                cfg,
                            )
                            # Reset start_ts after stream acquisition so cold MME startup does
                            # not eat into `no_speech_timeout_sec`.
                            start_ts = time.monotonic()
                            while True:
                                if stop_event.is_set():
                                    captured_chunks.clear()
                                    pre_roll.clear()
                                    return None, "interrupted"

                                try:
                                    chunk_ts, frame_bytes = audio_q.get(timeout=0.03)
                                except queue.Empty:
                                    now = time.monotonic()
                                    if not speech_started:
                                        if (now - start_ts) >= cfg.no_speech_timeout_sec:
                                            return None, "silence"
                                    else:
                                        if (now - last_speech_ts) >= cfg.silence_timeout_sec:
                                            break
                                        if (now - speech_start_ts) >= cfg.max_utterance_sec:
                                            break
                                    continue

                                if stop_event.is_set():
                                    captured_chunks.clear()
                                    pre_roll.clear()
                                    return None, "interrupted"

                                now = max(chunk_ts, time.monotonic())
                                data = np.frombuffer(frame_bytes, dtype="<i2")
                                rms = _rms_int16(data)

                                if not speech_started:
                                    pre_roll.append(frame_bytes)
                                    if rms >= cfg.vad_energy_threshold:
                                        speech_started = True
                                        speech_start_ts = chunk_ts
                                        last_speech_ts = chunk_ts
                                        captured_chunks.extend(pre_roll)
                                        pre_roll.clear()
                                    elif (now - start_ts) >= cfg.no_speech_timeout_sec:
                                        return None, "silence"
                                else:
                                    captured_chunks.append(frame_bytes)
                                    if rms >= cfg.vad_energy_threshold:
                                        last_speech_ts = max(last_speech_ts, chunk_ts)

                                    if (now - last_speech_ts) >= cfg.silence_timeout_sec:
                                        break
                                    if (now - speech_start_ts) >= cfg.max_utterance_sec:
                                        break
                        finally:
                            if audio_q is not None:
                                self._release_mic_queue(
                                    audio_q,
                                    owned_stream,
                                    cfg.persistent_mic_idle_sec,
                                )
                    else:
                        stream = sd.InputStream(
                            samplerate=sample_rate,
                            channels=channels,
                            dtype="int16",
                            blocksize=chunk_frames,
                            latency="low",
                        )
                        with stream:
                            while True:
                                if stop_event.is_set():
                                    captured_chunks.clear()
                                    pre_roll.clear()
                                    return None, "interrupted"

                                data, _overflowed = stream.read(chunk_frames)

                                if stop_event.is_set():
                                    captured_chunks.clear()
                                    pre_roll.clear()
                                    return None, "interrupted"

                                now = time.monotonic()
                                frame_bytes = np.ascontiguousarray(data, dtype="<i2").tobytes()
                                rms = _rms_int16(data)

                                if not speech_started:
                                    pre_roll.append(frame_bytes)
                                    if rms >= cfg.vad_energy_threshold:
                                        speech_started = True
                                        speech_start_ts = now
                                        last_speech_ts = now
                                        captured_chunks.extend(pre_roll)
                                        pre_roll.clear()
                                    elif (now - start_ts) >= cfg.no_speech_timeout_sec:
                                        return None, "silence"
                                else:
                                    captured_chunks.append(frame_bytes)
                                    if rms >= cfg.vad_energy_threshold:
                                        last_speech_ts = now

                                    if (now - last_speech_ts) >= cfg.silence_timeout_sec:
                                        break
                                    if (now - speech_start_ts) >= cfg.max_utterance_sec:
                                        break

                    if stop_event.is_set():
                        return None, "interrupted"

                    if not captured_chunks:
                        return None, "silence"

                    pcm = b"".join(captured_chunks)
                    if sample_rate != 16000 or channels != 1:
                        pcm = resample_pcm_16k_mono(pcm, sample_rate=sample_rate, channels=channels)
                        wav = pcm_to_wav(pcm, sample_rate=16000, channels=1)
                    else:
                        wav = pcm_to_wav(pcm, sample_rate=sample_rate, channels=channels)
                    return wav, "ok"

                except sd.PortAudioError as exc:
                    if attempt == 0:
                        logger.warning("Recording PortAudioError (%s); re-initializing and retrying once", exc)
                        try:
                            self._reinitialize_portaudio()
                            continue
                        except Exception as reinit_exc:
                            return None, f"error:{reinit_exc}"
                    logger.error("Recording failed after PortAudio re-init: %s", exc)
                    return None, f"error:{exc}"
                except Exception as exc:
                    logger.error("Unexpected recording error: %s", exc)
                    return None, f"error:{exc}"

        return None, "error:PortAudio unavailable"
