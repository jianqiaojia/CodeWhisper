"""Unit tests for PCM/WAV audio I/O, interruptible playback, VAD capture, Azure Speech, and local fallback."""

from __future__ import annotations

import asyncio
import math
import struct
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
import sounddevice as sd

from codewhisper.config import AudioSettings, AzureSpeechSettings
from codewhisper.speech.audio_io import (
    AudioDeviceManager,
    generate_chime_wav,
    pcm_to_wav,
    resample_pcm_16k_mono,
    wav_to_pcm,
)
from codewhisper.speech.azure_speech import (
    AzureSpeechError,
    AzureSpeechKeyResolver,
    AzureSpeechProvider,
    AzureSpeechQuotaError,
)
from codewhisper.speech.local_fallback import LocalFallbackProvider


def _make_sine_pcm(
    freq_hz: float = 440.0,
    duration_sec: float = 0.25,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
) -> bytes:
    n = int(round(sample_rate * duration_sec))
    out = bytearray(n * 2)
    amp = amplitude * 32767.0
    for i in range(n):
        val = int(round(amp * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate))))
        struct.pack_into("<h", out, i * 2, max(-32768, min(32767, val)))
    return bytes(out)


def test_pcm_to_wav_and_wav_to_pcm_roundtrip() -> None:
    original_pcm = _make_sine_pcm(freq_hz=520.0, duration_sec=0.1, sample_rate=16000)
    wav_bytes = pcm_to_wav(original_pcm, sample_rate=16000, channels=1)

    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes[8:12] == b"WAVE"

    pcm_out, sr, ch = wav_to_pcm(wav_bytes)
    assert sr == 16000
    assert ch == 1
    assert pcm_out == original_pcm


def test_pcm_to_wav_preserves_24khz_stereo() -> None:
    mono = _make_sine_pcm(freq_hz=440.0, duration_sec=0.05, sample_rate=24000)
    samples = np.frombuffer(mono, dtype="<i2")
    stereo = np.repeat(samples[:, None], 2, axis=1).astype("<i2").tobytes()
    wav_bytes = pcm_to_wav(stereo, sample_rate=24000, channels=2)

    pcm_out, sr, ch = wav_to_pcm(wav_bytes)
    assert sr == 24000
    assert ch == 2
    assert pcm_out == stereo

    mono_16k = resample_pcm_16k_mono(pcm_out, sample_rate=sr, channels=ch)
    expected_frames = int(round(len(samples) * (16000.0 / 24000.0)))
    assert abs((len(mono_16k) // 2) - expected_frames) <= 2


def test_generate_chime_wav_format_and_envelope() -> None:
    wav_bytes = generate_chime_wav(freq_hz=880.0, duration_ms=85, sample_rate=16000, volume=0.18)
    pcm, sr, ch = wav_to_pcm(wav_bytes)

    assert sr == 16000
    assert ch == 1
    samples = np.frombuffer(pcm, dtype="<i2")
    assert len(samples) == int(round(16000 * 0.085))
    # Fade-in/fade-out starts and ends at zero to avoid click artifacts.
    assert samples[0] == 0
    assert abs(int(samples[-1])) <= 2
    # Non-silent interior within expected amplitude envelope.
    peak = int(np.max(np.abs(samples)))
    assert 1000 < peak <= int(0.19 * 32767)


def test_play_wav_interruptible_stops_rapidly_on_stop_event() -> None:
    # 1.2s of audio so un-interrupted playback would take 40 x 30ms frames.
    long_pcm = _make_sine_pcm(duration_sec=1.2, sample_rate=16000)
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    frames_written: list[int] = []
    aborted = {"flag": False}

    class _FakeOutputStream:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> _FakeOutputStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            frames_written.append(int(data.shape[0]))
            time.sleep(0.015)

        def abort(self) -> None:
            aborted["flag"] = True

    stop_event = threading.Event()

    def _trigger_stop() -> None:
        time.sleep(0.035)
        stop_event.set()

    stopper = threading.Thread(target=_trigger_stop, daemon=True)
    mgr = AudioDeviceManager()

    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutputStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 2}),
    ):
        t0 = time.monotonic()
        stopper.start()
        completed = mgr.play_wav_interruptible(wav_bytes, stop_event, chunk_ms=30)
        elapsed = time.monotonic() - t0
        stopper.join(timeout=1.0)

    assert completed is False
    assert aborted["flag"] is True
    assert len(frames_written) < 10  # stopped well before all 40 frames
    assert elapsed < 0.25


def test_play_wav_interruptible_reinitializes_portaudio_on_error() -> None:
    wav_bytes = generate_chime_wav(duration_ms=60)
    attempts = {"count": 0}
    reinit_calls: list[str] = []

    class _FlakyOutputStream:
        def __init__(self, **kwargs: Any) -> None:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise sd.PortAudioError("RDP Remote Audio disconnected")

        def __enter__(self) -> _FlakyOutputStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            return None

        def abort(self) -> None:
            return None

    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FlakyOutputStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
        patch("codewhisper.speech.audio_io.sd._terminate", side_effect=lambda: reinit_calls.append("term")),
        patch("codewhisper.speech.audio_io.sd._initialize", side_effect=lambda: reinit_calls.append("init")),
    ):
        completed = mgr.play_wav_interruptible(wav_bytes, threading.Event(), chunk_ms=30)

    assert completed is True
    assert attempts["count"] == 2
    assert reinit_calls == ["term", "init"]


def test_record_utterance_discards_audio_when_interrupted() -> None:
    stop_event = threading.Event()
    loud_frame = np.full((480, 1), 8000, dtype="<i2")
    reads = {"count": 0}

    class _FakeInputStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeInputStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def read(self, frames: int) -> tuple[np.ndarray, bool]:
            reads["count"] += 1
            if reads["count"] >= 3:
                stop_event.set()
            return loud_frame[:frames], False

    mgr = AudioDeviceManager()
    cfg = AudioSettings(
        sample_rate=16000,
        channels=1,
        chunk_ms=30,
        vad_energy_threshold=0.01,
        silence_timeout_sec=1.0,
        no_speech_timeout_sec=5.0,
        max_utterance_sec=10.0,
        persistent_mic=False,
    )
    with patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInputStream):
        wav_out, status = mgr.record_utterance(stop_event, cfg)

    assert wav_out is None
    assert status == "interrupted"


def test_record_utterance_captures_speech_then_stops_on_silence() -> None:
    loud_frame = np.full((480, 1), 6000, dtype="<i2")
    silent_frame = np.zeros((480, 1), dtype="<i2")
    # 2 pre-roll silent frames, 4 loud speech frames, then silence until timeout
    frame_seq = [silent_frame, silent_frame, loud_frame, loud_frame, loud_frame, loud_frame]
    idx = {"i": 0}

    class _FakeInputStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeInputStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def read(self, frames: int) -> tuple[np.ndarray, bool]:
            i = idx["i"]
            idx["i"] += 1
            time.sleep(0.01)
            if i < len(frame_seq):
                return frame_seq[i][:frames], False
            return silent_frame[:frames], False

    mgr = AudioDeviceManager()
    cfg = AudioSettings(
        sample_rate=16000,
        channels=1,
        chunk_ms=30,
        vad_energy_threshold=0.01,
        silence_timeout_sec=0.05,
        no_speech_timeout_sec=2.0,
        max_utterance_sec=5.0,
        pre_roll_ms=60,
        persistent_mic=False,
    )
    with patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInputStream):
        wav_out, status = mgr.record_utterance(threading.Event(), cfg)

    assert status == "ok"
    assert wav_out is not None
    pcm, sr, ch = wav_to_pcm(wav_out)
    assert sr == 16000
    assert ch == 1
    assert len(pcm) > 480 * 2 * 4


def test_list_devices_headless_does_not_crash() -> None:
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.query_devices", side_effect=sd.PortAudioError("No audio")),
        patch("codewhisper.speech.audio_io.sd._terminate"),
        patch("codewhisper.speech.audio_io.sd._initialize"),
    ):
        info = mgr.list_devices()

    assert info["ok"] is False
    assert info["inputs"] == []
    assert info["outputs"] == []


@pytest.mark.asyncio
async def test_local_fallback_recognize_returns_unsupported() -> None:
    provider = LocalFallbackProvider()
    wav = generate_chime_wav(duration_ms=40)

    res = await provider.recognize_wav(wav, language="auto", coach_mode=False)

    assert res.status == "unsupported"
    assert res.provider == "local_fallback"
    assert "offline local stt" in res.error.lower()


@pytest.mark.asyncio
async def test_local_fallback_synthesize_returns_valid_wav_even_when_sapi_fails() -> None:
    provider = LocalFallbackProvider()

    with patch.dict("sys.modules", {"pyttsx3": None, "comtypes": None, "comtypes.client": None}):
        wav = await provider.synthesize_wav("Hello from offline fallback")

    assert wav[:4] == b"RIFF"
    pcm, sr, ch = wav_to_pcm(wav)
    assert sr == 16000
    assert ch == 1
    assert len(pcm) > 0


@pytest.mark.asyncio
async def test_local_fallback_synthesize_produces_non_empty_wav() -> None:
    provider = LocalFallbackProvider()
    wav = await provider.synthesize_wav("Offline check")

    assert wav[:4] == b"RIFF"
    pcm, sr, ch = wav_to_pcm(wav)
    assert sr == 16000
    assert ch == 1
    assert len(pcm) > 0


@pytest.mark.asyncio
async def test_azure_key_resolver_prefers_env_and_caches_sts_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-ephemeral-key-not-secret")
    cfg = AzureSpeechSettings(region="eastus2", sts_refresh_sec=480)
    resolver = AzureSpeechKeyResolver(cfg)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = "fake-sts-jwt-token"

    post_mock = AsyncMock(return_value=mock_resp)
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=MagicMock(post=post_mock))
    client_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("codewhisper.speech.azure_speech.httpx.AsyncClient", return_value=client_cm):
        tok1, key1 = await resolver.get_auth_material()
        tok2, key2 = await resolver.get_auth_material()

    assert tok1 == "fake-sts-jwt-token"
    assert key1 is None
    assert tok2 == "fake-sts-jwt-token"
    assert key2 is None
    # Cached STS token avoids duplicate HTTP exchange within TTL.
    assert post_mock.await_count == 1


@pytest.mark.asyncio
async def test_azure_provider_serializes_concurrent_calls_and_raises_quota_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-ephemeral-key-not-secret")
    cfg = AzureSpeechSettings(region="eastus2")
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("fake-sts-token", None))  # type: ignore[method-assign]

    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    in_flight = 0
    max_in_flight = 0

    def _slow_synth(text: str, voice: str, auth_token: str | None, sub_key: str | None) -> bytes:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.05)
        in_flight -= 1
        return generate_chime_wav(duration_ms=30)

    provider._synthesize_sync = _slow_synth  # type: ignore[method-assign]

    wav1, wav2 = await asyncio.gather(
        provider.synthesize_wav("one"),
        provider.synthesize_wav("two"),
    )
    assert wav1[:4] == b"RIFF"
    assert wav2[:4] == b"RIFF"
    assert max_in_flight == 1

    # Verify HTTP 429 / quota surfaces as typed AzureSpeechQuotaError.
    def _quota_synth(*args: Any, **kwargs: Any) -> bytes:
        raise AzureSpeechQuotaError("429 TooManyRequests")

    provider._synthesize_sync = _quota_synth  # type: ignore[method-assign]
    with patch("codewhisper.speech.azure_speech.asyncio.sleep", new=AsyncMock()):
        with pytest.raises(AzureSpeechQuotaError):
            await provider.synthesize_wav("three")


@pytest.mark.asyncio
async def test_azure_provider_retries_without_prosody_if_region_rejects_prosody() -> None:
    cfg = AzureSpeechSettings(region="eastus2")
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("fake-sts-token", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    seen_prosody_flags: list[bool] = []

    def _fake_recognize(
        pcm: bytes,
        *,
        language: str,
        coach_mode: bool,
        enable_prosody: bool,
        auth_token: str | None,
        subscription_key: str | None,
    ) -> Any:
        seen_prosody_flags.append(enable_prosody)
        if enable_prosody:
            raise AzureSpeechError("Prosody assessment is not supported on this endpoint")
        from codewhisper.models import RecognitionResult  # noqa: PLC0415

        return RecognitionResult(
            text="hello world",
            detected_language="en-US",
            provider=provider.name,
            status="ok",
        )

    provider._recognize_once_continuous_sync = _fake_recognize  # type: ignore[method-assign]
    res = await provider.recognize_wav(
        generate_chime_wav(duration_ms=40),
        language="auto",
        coach_mode=True,
    )
    assert res.status == "ok"
    assert res.text == "hello world"
    assert seen_prosody_flags == [True, False]


@pytest.mark.asyncio
async def test_azure_provider_tts_timeout_releases_semaphore_for_subsequent_calls() -> None:
    cfg = AzureSpeechSettings(region="eastus2")
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("fake-sts-token", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver, tts_timeout_sec=0.08)

    release_hung = threading.Event()
    calls = {"count": 0}

    def _synth(text: str, voice: str, auth_token: str | None, sub_key: str | None) -> bytes:
        calls["count"] += 1
        if calls["count"] == 1:
            release_hung.wait(timeout=2.0)
        return generate_chime_wav(duration_ms=30)

    provider._synthesize_sync = _synth  # type: ignore[method-assign]
    try:
        with pytest.raises(TimeoutError, match="TTS timed out"):
            await provider.synthesize_wav("hung request")

        # Semaphore must have been released cleanly so the next call succeeds promptly.
        wav = await asyncio.wait_for(provider.synthesize_wav("healthy request"), timeout=1.0)
        assert wav[:4] == b"RIFF"
        assert calls["count"] == 2
    finally:
        release_hung.set()


@pytest.mark.asyncio
async def test_azure_provider_stt_timeout_releases_semaphore_and_returns_error_result() -> None:
    cfg = AzureSpeechSettings(region="eastus2")
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("fake-sts-token", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver, stt_timeout_sec=0.08)

    release_hung = threading.Event()
    calls = {"count": 0}

    def _rec(*args: Any, **kwargs: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            release_hung.wait(timeout=2.0)
        from codewhisper.models import RecognitionResult  # noqa: PLC0415

        return RecognitionResult(
            text="recovered",
            detected_language="en-US",
            provider=provider.name,
            status="ok",
        )

    provider._recognize_once_continuous_sync = _rec  # type: ignore[method-assign]
    wav = generate_chime_wav(duration_ms=40)
    try:
        timed_out = await provider.recognize_wav(wav, language="auto", coach_mode=False)
        assert timed_out.status == "error"
        assert "timed out" in timed_out.error.lower()

        # Semaphore must be free for the subsequent recognition call.
        recovered = await asyncio.wait_for(
            provider.recognize_wav(wav, language="auto", coach_mode=False),
            timeout=1.0,
        )
        assert recovered.status == "ok"
        assert recovered.text == "recovered"
        assert calls["count"] == 2
    finally:
        release_hung.set()


# ----------------------------------------------------------------------
# Headphone Full-Duplex Callback Barge-In Tests
# ----------------------------------------------------------------------


def test_play_wav_with_barge_in_cuts_playback_and_captures_preroll_plus_speech() -> None:
    """Loud speech after grace period cuts OutputStream promptly and captures pre-roll + utterance."""
    long_pcm = _make_sine_pcm(duration_sec=1.5, sample_rate=16000)
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    state: dict[str, Any] = {
        "out_writes": 0,
        "out_aborted": False,
        "out_closed": False,
        "in_aborted": False,
        "in_closed": False,
        "in_callback": None,
        "feed_stop": threading.Event(),
    }

    soft_chunk = np.full((480, 1), 100, dtype="<i2")      # RMS ~0.003 (< 0.025)
    loud_chunk = np.full((480, 1), 6000, dtype="<i2")     # RMS ~0.183 (>= 0.025)
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)

        def abort(self) -> None:
            state["out_aborted"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            state["out_closed"] = True

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["in_callback"] = kwargs["callback"]
            self._feeder: threading.Thread | None = None

        def start(self) -> None:
            cb = state["in_callback"]

            def _feed() -> None:
                # 2 pre-roll soft chunks during/just after grace, then 5 loud speech chunks, then silence
                time.sleep(0.04)  # past 30ms grace
                for chunk in (soft_chunk, soft_chunk, loud_chunk, loud_chunk, loud_chunk, loud_chunk, loud_chunk):
                    if state["feed_stop"].is_set():
                        return
                    cb(chunk, 480, None, None)
                    time.sleep(0.008)
                for _ in range(15):
                    if state["feed_stop"].is_set():
                        return
                    cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            self._feeder = threading.Thread(target=_feed, daemon=True)
            self._feeder.start()

        def abort(self) -> None:
            state["in_aborted"] = True
            state["feed_stop"].set()

        def stop(self) -> None:
            state["feed_stop"].set()

        def close(self) -> None:
            state["in_closed"] = True

    cfg = AudioSettings(
        sample_rate=16000,
        channels=1,
        chunk_ms=30,
        vad_energy_threshold=0.012,
        silence_timeout_sec=0.06,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=30,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is False
    assert barged_wav is not None
    assert state["out_aborted"] is True
    assert state["out_closed"] is True
    assert state["in_aborted"] is True
    assert state["in_closed"] is True
    assert state["out_writes"] < 20  # cut well before all 50 playback chunks

    pcm, sr, ch = wav_to_pcm(barged_wav)
    assert sr == 16000
    assert ch == 1
    samples = np.frombuffer(pcm, dtype="<i2")
    # Pre-roll (2 soft chunks of 100) + 5 loud chunks of 6000 + trailing silence, without duplicating trigger chunks
    assert int(np.sum(samples == 100)) == 2 * 480
    assert int(np.sum(samples == 6000)) == 5 * 480


def test_play_wav_with_barge_in_respects_grace_period_and_ignores_soft_noise() -> None:
    """Loud transient during grace period and soft noise after grace do not trigger false barge-in."""
    short_pcm = _make_sine_pcm(duration_sec=0.18, sample_rate=16000)  # 6 x 30ms chunks
    wav_bytes = pcm_to_wav(short_pcm, sample_rate=16000, channels=1)

    loud_chunk = np.full((480, 1), 10000, dtype="<i2")
    soft_chunk = np.full((480, 1), 200, dtype="<i2")  # RMS ~0.006 < 0.025
    in_aborted = {"flag": False}

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            time.sleep(0.015)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            self._cb = kwargs["callback"]

        def start(self) -> None:
            # Push 5 loud chunks immediately during the 80ms grace window, then soft noise
            for _ in range(5):
                self._cb(loud_chunk, 480, None, None)

            def _soft_later() -> None:
                time.sleep(0.09)
                for _ in range(5):
                    self._cb(soft_chunk, 480, None, None)
                    time.sleep(0.005)

            threading.Thread(target=_soft_later, daemon=True).start()

        def abort(self) -> None:
            in_aborted["flag"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=80,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None
    assert in_aborted["flag"] is True


def test_play_wav_with_barge_in_aborts_cleanly_on_external_stop_event() -> None:
    """External stop_event during playback or mid-barge-in capture discards partial audio and returns (False, None)."""
    long_pcm = _make_sine_pcm(duration_sec=1.2, sample_rate=16000)
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)
    loud_chunk = np.full((480, 1), 7000, dtype="<i2")
    stop_event = threading.Event()
    out_aborted = {"flag": False}

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            time.sleep(0.015)

        def abort(self) -> None:
            out_aborted["flag"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            self._cb = kwargs["callback"]

        def start(self) -> None:
            def _feed_and_stop() -> None:
                time.sleep(0.03)
                # Trigger barge-in capture, then fire external stop_event mid-capture
                for _ in range(4):
                    self._cb(loud_chunk, 480, None, None)
                    time.sleep(0.005)
                time.sleep(0.02)
                stop_event.set()

            threading.Thread(target=_feed_and_stop, daemon=True).start()

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        silence_timeout_sec=1.5,
        max_utterance_sec=5.0,
        barge_in_enabled=True,
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=10,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, stop_event, cfg)

    assert completed is False
    assert barged_wav is None
    assert out_aborted["flag"] is True


def test_play_wav_with_barge_in_falls_back_gracefully_on_input_open_error_and_disabled_flag() -> None:
    """If InputStream raises PortAudioError, playback still finishes cleanly; barge_in_enabled=False delegates."""
    wav_bytes = generate_chime_wav(duration_ms=60)
    writes = {"count": 0}
    reinit_calls: list[str] = []

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeOutStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            writes["count"] += 1

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    mgr = AudioDeviceManager()

    # Case 1: InputStream fails to open -> output-only playback still finishes without PortAudio re-init
    cfg_on = AudioSettings(chunk_ms=30, barge_in_enabled=True)
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", side_effect=sd.PortAudioError("Mic busy")),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
        patch("codewhisper.speech.audio_io.sd._terminate", side_effect=lambda: reinit_calls.append("term")),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg_on)

    assert completed is True
    assert barged_wav is None
    assert writes["count"] > 0
    assert reinit_calls == []  # Never re-initialized PortAudio on a healthy speaker!

    # Case 2: barge_in_enabled=False delegates directly to play_wav_interruptible (never opens InputStream)
    cfg_off = AudioSettings(chunk_ms=30, barge_in_enabled=False)
    in_mock = MagicMock()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", in_mock),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed2, barged_wav2 = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg_off)

    assert completed2 is True
    assert barged_wav2 is None
    assert in_mock.call_count == 0


def test_play_wav_with_barge_in_grace_uses_capture_timestamp_not_drain_time() -> None:
    """Loud chunks captured DURING grace_sec must not trigger barge-in even if drained AFTER grace_sec."""
    short_pcm = _make_sine_pcm(duration_sec=0.18, sample_rate=16000)  # 6 x 30ms chunks
    wav_bytes = pcm_to_wav(short_pcm, sample_rate=16000, channels=1)

    loud_chunk = np.full((480, 1), 12000, dtype="<i2")
    cb_holder: dict[str, Any] = {"cb": None, "writes": 0}

    class _SlowFirstWriteOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            cb_holder["writes"] += 1
            if cb_holder["writes"] == 1:
                # Immediately capture 4 loud chunks during the 50ms grace window (at t ~ 0-5ms),
                # then stall write() past grace_sec (80ms) so _drain_pending_input() runs AFTER grace_sec.
                cb = cb_holder["cb"]
                for _ in range(4):
                    cb(loud_chunk, 480, None, None)
                time.sleep(0.08)
            else:
                time.sleep(0.005)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _DelayedDrainInStream:
        def __init__(self, **kwargs: Any) -> None:
            cb_holder["cb"] = kwargs["callback"]

        def start(self) -> None:
            return None

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        barge_in_enabled=True,
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=50,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _SlowFirstWriteOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _DelayedDrainInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None


def test_play_wav_with_barge_in_auto_suppresses_speaker_echo_during_grace() -> None:
    """In auto mode, speaker echo picked up during grace closes InputStream early and completes TTS cleanly."""
    # Amplitude 0.20 sine -> RMS ~ 0.141; echo chunk 1638 -> RMS ~ 0.050 (ratio ~ 0.35 >= 0.22).
    long_pcm = _make_sine_pcm(duration_sec=0.45, sample_rate=16000, amplitude=0.20)  # 15 x 30ms chunks
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    echo_chunk = np.full((480, 1), 1638, dtype="<i2")  # RMS ~ 0.050, ratio ~ 0.35
    state: dict[str, Any] = {
        "out_writes": 0,
        "in_aborted_at_write": None,
        "in_closed": False,
        "cb": None,
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            cb = state["cb"]
            # Feed echo chunks synchronously on each playback write (grace covers first 2-3 writes,
            # then post-grace writes continue feeding echo that must NOT self-interrupt).
            if cb is not None and state["in_aborted_at_write"] is None:
                cb(echo_chunk, 480, None, None)
            time.sleep(0.015)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            return None

        def abort(self) -> None:
            if state["in_aborted_at_write"] is None:
                state["in_aborted_at_write"] = state["out_writes"]

        def stop(self) -> None:
            return None

        def close(self) -> None:
            state["in_closed"] = True

    cfg = AudioSettings(
        chunk_ms=30,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=40,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None
    assert state["out_writes"] == 15  # played full WAV cleanly
    assert state["in_closed"] is True
    assert state["in_aborted_at_write"] is not None
    assert state["in_aborted_at_write"] < 15  # InputStream closed early on echo detection


def test_play_wav_with_barge_in_auto_suppresses_echo_on_slow_mme_post_grace_startup() -> None:
    """In auto mode, 0 grace chunks + first 3 post-grace echo callbacks suppress barge-in and finish TTS."""
    # Amplitude 0.20 sine -> RMS ~ 0.141; echo chunk 1638 -> RMS ~ 0.050 (ratio ~ 0.35 >= 0.22).
    long_pcm = _make_sine_pcm(duration_sec=0.45, sample_rate=16000, amplitude=0.20)  # 15 x 30ms chunks
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    echo_chunk = np.full((480, 1), 1638, dtype="<i2")
    state: dict[str, Any] = {
        "out_writes": 0,
        "in_aborted_at_write": None,
        "in_closed": False,
        "cb": None,
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)
            # Simulate slow MME RDP startup: 0 callbacks during grace (writes 1-3, >35ms),
            # then speaker echo starts arriving on write 4 onward.
            if state["out_writes"] >= 4 and state["cb"] is not None and state["in_aborted_at_write"] is None:
                state["cb"](echo_chunk, 480, None, None)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            return None

        def abort(self) -> None:
            if state["in_aborted_at_write"] is None:
                state["in_aborted_at_write"] = state["out_writes"]

        def stop(self) -> None:
            return None

        def close(self) -> None:
            state["in_closed"] = True

    cfg = AudioSettings(
        chunk_ms=30,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=30,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None
    assert state["out_writes"] == 15
    assert state["in_closed"] is True
    assert state["in_aborted_at_write"] is not None
    assert state["in_aborted_at_write"] < 15


def test_play_wav_with_barge_in_auto_allows_headphone_user_speech() -> None:
    """In auto mode with headphones (quiet grace mic), user speech cuts playback and returns captured WAV."""
    long_pcm = _make_sine_pcm(duration_sec=1.2, sample_rate=16000, amplitude=0.25)  # 40 x 30ms chunks
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    quiet_chunk = np.full((480, 1), 65, dtype="<i2")      # RMS ~ 0.002 (headphone mic floor)
    speech_chunk = np.full((480, 1), 2621, dtype="<i2")   # RMS ~ 0.080 (user speech)
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    state: dict[str, Any] = {
        "out_writes": 0,
        "out_aborted": False,
        "cb": None,
        "feed_stop": threading.Event(),
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)

        def abort(self) -> None:
            state["out_aborted"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            cb = state["cb"]

            def _feed() -> None:
                # 2 quiet chunks inside the 45ms grace window, then 3 loud speech chunks post-grace, then silence
                time.sleep(0.01)
                for _ in range(2):
                    if state["feed_stop"].is_set():
                        return
                    cb(quiet_chunk, 480, None, None)
                    time.sleep(0.01)
                time.sleep(0.03)  # cross 45ms grace
                for _ in range(3):
                    if state["feed_stop"].is_set():
                        return
                    cb(speech_chunk, 480, None, None)
                    time.sleep(0.008)
                for _ in range(12):
                    if state["feed_stop"].is_set():
                        return
                    cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            threading.Thread(target=_feed, daemon=True).start()

        def abort(self) -> None:
            state["feed_stop"].set()

        def stop(self) -> None:
            state["feed_stop"].set()

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        silence_timeout_sec=0.06,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=45,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is False
    assert barged_wav is not None
    assert state["out_aborted"] is True
    assert state["out_writes"] < 20
    pcm, sr, ch = wav_to_pcm(barged_wav)
    assert sr == 16000
    assert ch == 1
    samples = np.frombuffer(pcm, dtype="<i2")
    assert int(np.sum(samples == 65)) == 2 * 480
    assert int(np.sum(samples == 2621)) == 3 * 480


def test_play_wav_with_barge_in_mode_off_delegates_without_input_stream() -> None:
    """barge_in_mode='off' delegates directly to play_wav_interruptible without opening InputStream."""
    wav_bytes = generate_chime_wav(duration_ms=60)
    writes = {"count": 0}
    in_mock = MagicMock()

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeOutStream:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            writes["count"] += 1

        def abort(self) -> None:
            return None

    cfg_off = AudioSettings(chunk_ms=30, barge_in_enabled=True, barge_in_mode="off")
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", in_mock),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg_off)

    assert completed is True
    assert barged_wav is None
    assert writes["count"] > 0
    assert in_mock.call_count == 0


def test_play_wav_with_barge_in_mode_always_interrupts_despite_loud_grace() -> None:
    """barge_in_mode='always' ignores echo calibration and interrupts even if grace had loud audio."""
    long_pcm = _make_sine_pcm(duration_sec=1.2, sample_rate=16000, amplitude=0.20)
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    loud_chunk = np.full((480, 1), 3000, dtype="<i2")  # RMS ~ 0.092, ratio ~ 0.65 (would suppress in auto)
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    state: dict[str, Any] = {
        "out_writes": 0,
        "out_aborted": False,
        "cb": None,
        "feed_stop": threading.Event(),
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)

        def abort(self) -> None:
            state["out_aborted"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            cb = state["cb"]

            def _feed() -> None:
                # Loud audio during grace, then loud speech after grace -> must still interrupt in "always" mode
                time.sleep(0.01)
                for _ in range(2):
                    if state["feed_stop"].is_set():
                        return
                    cb(loud_chunk, 480, None, None)
                    time.sleep(0.01)
                time.sleep(0.03)  # cross 45ms grace
                for _ in range(3):
                    if state["feed_stop"].is_set():
                        return
                    cb(loud_chunk, 480, None, None)
                    time.sleep(0.008)
                for _ in range(12):
                    if state["feed_stop"].is_set():
                        return
                    cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            threading.Thread(target=_feed, daemon=True).start()

        def abort(self) -> None:
            state["feed_stop"].set()

        def stop(self) -> None:
            state["feed_stop"].set()

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        silence_timeout_sec=0.06,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        barge_in_enabled=True,
        barge_in_mode="always",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=45,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is False
    assert barged_wav is not None
    assert state["out_aborted"] is True
    assert state["out_writes"] < 20


def test_play_wav_with_barge_in_auto_stays_armed_through_leading_tts_silence() -> None:
    """In auto mode, 200ms leading TTS silence keeps calibration armed until audible TTS + echo arrives."""
    # 200ms leading silence (~7 x 30ms chunks) followed by 450ms audible sine (~15 x 30ms chunks)
    leading_silence = bytes(int(16000 * 0.20) * 2)
    audible_pcm = _make_sine_pcm(duration_sec=0.45, sample_rate=16000, amplitude=0.20)
    wav_bytes = pcm_to_wav(leading_silence + audible_pcm, sample_rate=16000, channels=1)

    quiet_chunk = np.full((480, 1), 40, dtype="<i2")    # RMS ~ 0.001 during leading silence
    echo_chunk = np.full((480, 1), 1638, dtype="<i2")   # RMS ~ 0.050, ratio ~ 0.35 once audible
    state: dict[str, Any] = {
        "out_writes": 0,
        "in_aborted_at_write": None,
        "in_closed": False,
        "cb": None,
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)
            cb = state["cb"]
            if cb is not None and state["in_aborted_at_write"] is None:
                out_rms = float(np.sqrt(np.mean(np.square(data.astype(np.float64) / 32768.0))))
                cb(echo_chunk if out_rms >= 0.015 else quiet_chunk, 480, None, None)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            return None

        def abort(self) -> None:
            if state["in_aborted_at_write"] is None:
                state["in_aborted_at_write"] = state["out_writes"]

        def stop(self) -> None:
            return None

        def close(self) -> None:
            state["in_closed"] = True

    cfg = AudioSettings(
        chunk_ms=30,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=40,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None
    assert state["out_writes"] == 22  # played full WAV cleanly
    assert state["in_closed"] is True
    assert state["in_aborted_at_write"] is not None
    # Calibration stayed armed past the 7 silent chunks and closed early once audible echo arrived
    assert 7 < state["in_aborted_at_write"] < 22


def test_play_wav_with_barge_in_auto_tail_window_catches_late_grace_echo() -> None:
    """In auto mode, early pre-echo room silence in grace does not dilute late-grace speaker echo."""
    long_pcm = _make_sine_pcm(duration_sec=0.48, sample_rate=16000, amplitude=0.20)  # 16 x 30ms chunks
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    silent_chunk = np.full((480, 1), 30, dtype="<i2")   # pre-echo room silence before acoustic/RDP round-trip
    echo_chunk = np.full((480, 1), 1638, dtype="<i2")   # late-grace speaker echo (RMS ~ 0.050, ratio ~ 0.35)
    state: dict[str, Any] = {
        "out_writes": 0,
        "in_aborted_at_write": None,
        "in_closed": False,
        "cb": None,
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            cb = state["cb"]
            if cb is not None and state["in_aborted_at_write"] is None:
                # Writes 1-3 (inside 95ms grace): early pre-echo room silence
                # Writes 4-6 (still inside 95ms grace): real speaker echo arrives
                # Writes 7+ (post-grace): continued speaker echo that must be suppressed
                if state["out_writes"] <= 3:
                    cb(silent_chunk, 480, None, None)
                else:
                    cb(echo_chunk, 480, None, None)
            time.sleep(0.015)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            return None

        def abort(self) -> None:
            if state["in_aborted_at_write"] is None:
                state["in_aborted_at_write"] = state["out_writes"]

        def stop(self) -> None:
            return None

        def close(self) -> None:
            state["in_closed"] = True

    cfg = AudioSettings(
        chunk_ms=30,
        persistent_mic=False,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=95,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is True
    assert barged_wav is None
    assert state["out_writes"] == 16
    assert state["in_closed"] is True
    assert state["in_aborted_at_write"] is not None
    assert state["in_aborted_at_write"] < 16


def test_play_wav_with_barge_in_auto_slow_mme_headphones_exits_early_and_captures_speech() -> None:
    """Slow MME headphone startup (0 grace chunks, 2 quiet post-grace chunks, then 3 speech chunks) captures speech."""
    long_pcm = _make_sine_pcm(duration_sec=1.2, sample_rate=16000, amplitude=0.25)  # 40 x 30ms chunks
    wav_bytes = pcm_to_wav(long_pcm, sample_rate=16000, channels=1)

    quiet_chunk = np.full((480, 1), 65, dtype="<i2")      # RMS ~ 0.002 (headphone mic floor)
    speech_chunk = np.full((480, 1), 2621, dtype="<i2")   # RMS ~ 0.080 (user speech)
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    state: dict[str, Any] = {
        "out_writes": 0,
        "out_aborted": False,
        "cb": None,
        "feed_stop": threading.Event(),
    }

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            state["out_writes"] += 1
            time.sleep(0.015)

        def abort(self) -> None:
            state["out_aborted"] = True

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            state["cb"] = kwargs["callback"]

        def start(self) -> None:
            cb = state["cb"]

            def _feed() -> None:
                # 0 callbacks during the 30ms grace window (slow MME startup), then 2 quiet post-grace chunks
                # (triggers majority=2 non-echo early exit), then 3 user speech chunks, then silence.
                time.sleep(0.045)
                for chunk in (quiet_chunk, quiet_chunk, speech_chunk, speech_chunk, speech_chunk):
                    if state["feed_stop"].is_set():
                        return
                    cb(chunk, 480, None, None)
                    time.sleep(0.008)
                for _ in range(12):
                    if state["feed_stop"].is_set():
                        return
                    cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            threading.Thread(target=_feed, daemon=True).start()

        def abort(self) -> None:
            state["feed_stop"].set()

        def stop(self) -> None:
            state["feed_stop"].set()

        def close(self) -> None:
            return None

    cfg = AudioSettings(
        chunk_ms=30,
        silence_timeout_sec=0.06,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        barge_in_enabled=True,
        barge_in_mode="auto",
        barge_in_energy_threshold=0.025,
        barge_in_consecutive_chunks=3,
        barge_in_grace_ms=30,
        barge_in_echo_ratio_threshold=0.22,
        barge_in_echo_calib_chunks=3,
    )
    mgr = AudioDeviceManager()
    with (
        patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
        patch("codewhisper.speech.audio_io.sd.InputStream", _FakeInStream),
        patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
    ):
        completed, barged_wav = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)

    assert completed is False
    assert barged_wav is not None
    assert state["out_aborted"] is True
    assert state["out_writes"] < 20
    pcm, sr, ch = wav_to_pcm(barged_wav)
    assert sr == 16000
    assert ch == 1
    samples = np.frombuffer(pcm, dtype="<i2")
    assert int(np.sum(samples == 65)) == 2 * 480
    assert int(np.sum(samples == 2621)) == 3 * 480


# ----------------------------------------------------------------------
# V2 Speed & Sweet Voice Tests: Fast REST TTS, Fast Transcription STT & Persistent Warm Mic
# ----------------------------------------------------------------------


def test_azure_build_tts_ssml_escapes_xml_and_applies_style_and_rate() -> None:
    ssml = AzureSpeechProvider._build_tts_ssml(
        text="A < B & C > D",
        voice="zh-CN-XiaoxiaoMultilingualNeural",
        style="cheerful",
        rate="+8%",
    )
    assert 'xml:lang="zh-CN"' in ssml
    assert 'name="zh-CN-XiaoxiaoMultilingualNeural"' in ssml
    assert '<mstts:express-as style="cheerful">' in ssml
    assert '<prosody rate="+8%">' in ssml
    assert "A &lt; B &amp; C &gt; D" in ssml
    assert "A < B" not in ssml

    # Zero rate / empty style omits wrapper tags cleanly
    plain_ssml = AzureSpeechProvider._build_tts_ssml(
        text="Hello world",
        voice="en-US-AvaMultilingualNeural",
        style="",
        rate="+0%",
    )
    assert 'xml:lang="en-US"' in plain_ssml
    assert "<mstts:express-as" not in plain_ssml
    assert "<prosody" not in plain_ssml
    assert "Hello world" in plain_ssml


def test_azure_build_tts_ssml_sanitizes_malformed_voice_prefix_for_xml_lang() -> None:
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    malformed_voices = [
        'en-"-Test',
        'en-US" injected="1-Voice',
        "zh-123-BadRegion",
        "x-y-TooShort",
        "ab-<script>-Voice",
    ]
    for bad_voice in malformed_voices:
        ssml = AzureSpeechProvider._build_tts_ssml(
            text="Safe text",
            voice=bad_voice,
            style="cheerful",
            rate="+8%",
        )
        assert 'xml:lang="en-US"' in ssml
        # Must parse as valid XML without attribute breakout
        root = ET.fromstring(ssml)
        assert root.attrib["{http://www.w3.org/XML/1998/namespace}lang"] == "en-US"
        voice_el = root.find("{http://www.w3.org/2001/10/synthesis}voice")
        assert voice_el is not None
        assert voice_el.attrib["name"] == bad_voice


@pytest.mark.asyncio
async def test_azure_rest_tts_429_retries_once_and_unstyled_cache_is_keyed_by_voice_and_style() -> None:
    wav_ok = generate_chime_wav(duration_ms=30)
    cfg = AzureSpeechSettings(
        region="eastus2",
        default_voice="zh-CN-XiaoxiaoMultilingualNeural",
        voice_style="cheerful",
        speech_rate="+8%",
        use_fast_rest=True,
    )
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("tok-live", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    # 1. REST TTS 429 retries once after backoff and succeeds on attempt 1
    tts_responses = [
        MagicMock(status_code=429, content=b"Too Many Requests"),
        MagicMock(status_code=200, content=wav_ok),
    ]
    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=lambda *args, **kwargs: tts_responses.pop(0))
    fake_client.aclose = AsyncMock()
    provider._http_client = fake_client

    with patch("codewhisper.speech.azure_speech.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        out = await provider.synthesize_wav("Hello retry", voice="zh-CN-XiaoxiaoMultilingualNeural")
    assert out == wav_ok
    assert fake_client.post.await_count == 2
    sleep_mock.assert_awaited_once_with(0.6)

    # 2. Persistent 429 across both attempts propagates AzureSpeechQuotaError
    persistent_429 = [
        MagicMock(status_code=429, content=b"Too Many Requests"),
        MagicMock(status_code=429, content=b"Too Many Requests"),
    ]
    fake_client.post = AsyncMock(side_effect=lambda *args, **kwargs: persistent_429.pop(0))
    with patch("codewhisper.speech.azure_speech.asyncio.sleep", new=AsyncMock()) as sleep_mock2:
        with pytest.raises(AzureSpeechQuotaError):
            await provider.synthesize_wav("Still throttled", voice="zh-CN-XiaoxiaoMultilingualNeural")
    assert fake_client.post.await_count == 2
    sleep_mock2.assert_awaited_once_with(0.6)

    # 3. _unstyled_voices is keyed by (voice, style, role) so switching voice_style still tries the new style
    sent_ssml: list[str] = []

    async def _capture_post(url: str, *, content: bytes = b"", **kwargs: Any) -> Any:
        _ = url, kwargs
        sent_ssml.append(content.decode("utf-8"))
        return MagicMock(status_code=200, content=wav_ok)

    provider._unstyled_voices.add(("en-US-VoiceA", "cheerful", ""))
    cfg.voice_style = "friendly"
    fake_client.post = AsyncMock(side_effect=_capture_post)
    out_new_style = await provider.synthesize_wav("New style", voice="en-US-VoiceA")
    assert out_new_style == wav_ok
    assert '<mstts:express-as style="friendly">' in sent_ssml[0]

    await provider.aclose()


@pytest.mark.asyncio
async def test_azure_fast_rest_stt_401_refreshes_key_and_429_retries_once() -> None:
    wav_in = generate_chime_wav(duration_ms=40)
    cfg = AzureSpeechSettings(
        region="eastus2",
        bilingual_languages=["zh-CN", "en-US"],
        use_fast_rest=True,
    )
    resolver = AzureSpeechKeyResolver(cfg)
    keys_iter = iter(["stale-key", "fresh-key", "fresh-key", "fresh-key"])
    resolver.get_subscription_key = AsyncMock(side_effect=lambda: next(keys_iter))  # type: ignore[method-assign]
    resolver.invalidate_all = MagicMock()  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    seen_keys: list[str] = []
    stt_responses: list[Any] = [
        # Case 1: HTTP 401 -> invalidate_all + retry with fresh key -> 200
        MagicMock(status_code=401, json=MagicMock(return_value={})),
        MagicMock(
            status_code=200,
            json=MagicMock(
                return_value={
                    "combinedPhrases": [{"text": "refreshed key worked"}],
                    "phrases": [{"text": "refreshed key worked", "locale": "en-US"}],
                }
            ),
        ),
        # Case 2: HTTP 429 -> backoff 0.6s + retry once -> 200
        MagicMock(status_code=429, json=MagicMock(return_value={})),
        MagicMock(
            status_code=200,
            json=MagicMock(
                return_value={
                    "combinedPhrases": [{"text": "retried after 429"}],
                    "phrases": [{"text": "retried after 429", "locale": "en-US"}],
                }
            ),
        ),
    ]

    async def _fake_post(url: str, *, headers: dict[str, str] | None = None, **kwargs: Any) -> Any:
        _ = url, kwargs
        seen_keys.append((headers or {}).get("Ocp-Apim-Subscription-Key", ""))
        return stt_responses.pop(0)

    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=_fake_post)
    fake_client.aclose = AsyncMock()
    provider._http_client = fake_client

    # 1. 401 invalidates cached key and succeeds on retry without falling back to SDK
    with patch.object(AzureSpeechProvider, "_recognize_once_continuous_sync") as sdk_mock:
        res1 = await provider.recognize_wav(wav_in, language="auto", coach_mode=False)
    assert res1.status == "ok"
    assert res1.text == "refreshed key worked"
    assert resolver.invalidate_all.call_count == 1
    assert seen_keys == ["stale-key", "fresh-key"]
    assert sdk_mock.call_count == 0

    # 2. 429 backs off once and succeeds on retry
    with patch("codewhisper.speech.azure_speech.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        res2 = await provider.recognize_wav(wav_in, language="auto", coach_mode=False)
    assert res2.status == "ok"
    assert res2.text == "retried after 429"
    sleep_mock.assert_awaited_once_with(0.6)

    await provider.aclose()


@pytest.mark.asyncio
async def test_azure_rest_tts_style_400_fallback_401_refresh_and_sdk_fallback() -> None:
    wav_ok = generate_chime_wav(duration_ms=30)
    cfg = AzureSpeechSettings(
        region="eastus2",
        default_voice="zh-CN-XiaoxiaoMultilingualNeural",
        voice_style="cheerful",
        speech_rate="+8%",
        use_fast_rest=True,
    )
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            ("tok-initial", None),
            ("tok-initial", None),
            ("tok-stale", None),
            ("tok-refreshed", None),
            ("tok-ok", None),
            ("tok-sdk", None),
        ]
    )
    resolver.invalidate_token = MagicMock()  # type: ignore[method-assign]

    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    sent_payloads: list[tuple[str, dict[str, str]]] = []
    responses: list[Any] = [
        # Call 1: styled SSML gets HTTP 400 -> retry plain SSML gets 200 and caches unstyled voice
        MagicMock(status_code=400, content=b"Bad SSML style"),
        MagicMock(status_code=200, content=wav_ok),
        # Call 2 on same voice: skips style immediately (1 request only)
        MagicMock(status_code=200, content=wav_ok),
        # Call 3 on another voice: HTTP 401 -> refreshes STS token -> 200
        MagicMock(status_code=401, content=b"Unauthorized"),
        MagicMock(status_code=200, content=wav_ok),
        # Call 4: network error -> falls back transparently to SDK
        RuntimeError("connection reset"),
    ]

    async def _fake_post(url: str, *, content: bytes = b"", headers: dict[str, str] | None = None, **kwargs: Any) -> Any:
        _ = url, kwargs
        sent_payloads.append((content.decode("utf-8"), dict(headers or {})))
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=_fake_post)
    fake_client.aclose = AsyncMock()
    provider._http_client = fake_client

    # 1. Style 400 fallback + XML escaping
    out1 = await provider.synthesize_wav("Fix a < b & c", voice="en-US-NoStyleVoice")
    assert out1 == wav_ok
    assert ("en-US-NoStyleVoice", "cheerful", "") in provider._unstyled_voices
    assert "<mstts:express-as" in sent_payloads[0][0]
    assert "a &lt; b &amp; c" in sent_payloads[0][0]
    assert "<mstts:express-as" not in sent_payloads[1][0]
    assert '<prosody rate="+8%">' in sent_payloads[1][0]

    # 2. Cached unstyled voice skips 400 retry on subsequent call
    out2 = await provider.synthesize_wav("Second turn", voice="en-US-NoStyleVoice")
    assert out2 == wav_ok
    assert len(sent_payloads) == 3
    assert "<mstts:express-as" not in sent_payloads[2][0]

    # 3. 401 triggers invalidate_token + refresh retry
    out3 = await provider.synthesize_wav("Refresh test", voice="zh-CN-XiaoxiaoMultilingualNeural")
    assert out3 == wav_ok
    assert resolver.invalidate_token.call_count == 1
    assert sent_payloads[3][1]["Authorization"] == "Bearer tok-stale"
    assert sent_payloads[4][1]["Authorization"] == "Bearer tok-refreshed"

    # 4. REST network error falls back cleanly to SDK `_synthesize_sync`
    sdk_wav = generate_chime_wav(duration_ms=45)
    with patch.object(AzureSpeechProvider, "_synthesize_sync", return_value=sdk_wav) as sdk_mock:
        out4 = await provider.synthesize_wav("SDK fallback", voice="zh-CN-XiaoxiaoMultilingualNeural")
    assert out4 == sdk_wav
    assert sdk_mock.call_count == 1

    await provider.aclose()
    assert fake_client.aclose.await_count == 1


@pytest.mark.asyncio
async def test_azure_fast_transcription_rest_stt_bilingual_silence_fallback_and_coach_mode() -> None:
    wav_in = generate_chime_wav(duration_ms=40)
    cfg = AzureSpeechSettings(
        region="eastus2",
        bilingual_languages=["zh-CN", "en-US"],
        use_fast_rest=True,
    )
    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_subscription_key = AsyncMock(return_value="ephemeral-sub-key")  # type: ignore[method-assign]
    resolver.get_auth_material = AsyncMock(return_value=("fake-sts-token", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    posted_calls: list[dict[str, Any]] = []
    responses: list[Any] = [
        # 1. Bilingual zh-CN transcript
        MagicMock(
            status_code=200,
            json=MagicMock(
                return_value={
                    "combinedPhrases": [{"text": "今天天气怎么样"}],
                    "phrases": [{"text": "今天天气怎么样", "locale": "zh-CN"}],
                }
            ),
        ),
        # 2. Empty transcript -> silence
        MagicMock(
            status_code=200,
            json=MagicMock(return_value={"combinedPhrases": [{"text": ""}], "phrases": []}),
        ),
        # 3. HTTP 500 -> transparent fallback to SDK
        MagicMock(status_code=500, json=MagicMock(return_value={})),
    ]

    async def _fake_post(url: str, *, headers: dict[str, str] | None = None, files: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        _ = kwargs
        posted_calls.append({"url": url, "headers": dict(headers or {}), "files": files})
        return responses.pop(0)

    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=_fake_post)
    fake_client.aclose = AsyncMock()
    provider._http_client = fake_client

    # 1. Fast REST STT succeeds with bilingual locales
    res1 = await provider.recognize_wav(wav_in, language="auto", coach_mode=False)
    assert res1.status == "ok"
    assert res1.text == "今天天气怎么样"
    assert res1.detected_language == "zh-CN"
    assert res1.provider == "azure_personal_f0"
    assert "transcriptions:transcribe?api-version=2024-11-15" in posted_calls[0]["url"]
    assert posted_calls[0]["headers"]["Ocp-Apim-Subscription-Key"] == "ephemeral-sub-key"
    assert '"zh-CN"' in posted_calls[0]["files"]["definition"][1]
    assert '"en-US"' in posted_calls[0]["files"]["definition"][1]

    # 2. Silence response from Fast REST
    res2 = await provider.recognize_wav(wav_in, language="en-US", coach_mode=False)
    assert res2.status == "silence"
    assert res2.detected_language == "en-US"

    # 3. REST 500 falls back cleanly to SDK continuous STT
    from codewhisper.models import RecognitionResult  # noqa: PLC0415

    sdk_result = RecognitionResult(
        text="sdk fallback ok",
        detected_language="en-US",
        provider="azure_personal_f0",
        status="ok",
    )
    with patch.object(AzureSpeechProvider, "_recognize_once_continuous_sync", return_value=sdk_result) as sdk_mock:
        res3 = await provider.recognize_wav(wav_in, language="auto", coach_mode=False)
    assert res3.status == "ok"
    assert res3.text == "sdk fallback ok"
    assert sdk_mock.call_count == 1

    # 4. coach_mode=True bypasses Fast REST and always uses SDK Pronunciation Assessment path
    coach_result = RecognitionResult(
        text="Pronunciation check",
        detected_language="en-US",
        provider="azure_personal_f0",
        status="ok",
    )
    post_count_before_coach = len(posted_calls)
    with patch.object(AzureSpeechProvider, "_recognize_once_continuous_sync", return_value=coach_result) as coach_mock:
        res4 = await provider.recognize_wav(wav_in, language="auto", coach_mode=True)
    assert res4.status == "ok"
    assert res4.text == "Pronunciation check"
    assert coach_mock.call_count == 1
    assert len(posted_calls) == post_count_before_coach

    await provider.aclose()


def test_persistent_warm_mic_reused_across_playback_and_record_and_closed_on_idle_or_shutdown() -> None:
    """Warm persistent callback InputStream opens ONCE across play_wav_with_barge_in + record_utterance,
    auto-closes after idle timeout, and closes cleanly on close() / PortAudio re-init."""
    short_pcm = _make_sine_pcm(duration_sec=0.12, sample_rate=16000, amplitude=0.10)
    wav_bytes = pcm_to_wav(short_pcm, sample_rate=16000, channels=1)

    quiet_chunk = np.full((480, 1), 30, dtype="<i2")
    loud_chunk = np.full((480, 1), 6500, dtype="<i2")
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    created_streams: list[Any] = []

    class _FakeOutStream:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

        def write(self, data: np.ndarray) -> None:
            time.sleep(0.01)

        def abort(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _WarmFakeInStream:
        def __init__(self, **kwargs: Any) -> None:
            self.cb = kwargs["callback"]
            self.active = False
            self.aborted = False
            self.closed = False
            created_streams.append(self)

        def start(self) -> None:
            self.active = True

        def abort(self) -> None:
            self.aborted = True
            self.active = False

        def stop(self) -> None:
            self.active = False

        def close(self) -> None:
            self.closed = True
            self.active = False

    cfg = AudioSettings(
        sample_rate=16000,
        channels=1,
        chunk_ms=30,
        vad_energy_threshold=0.012,
        silence_timeout_sec=0.05,
        no_speech_timeout_sec=1.0,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        persistent_mic=True,
        persistent_mic_idle_sec=0.15,
        barge_in_enabled=True,
        barge_in_mode="always",
        barge_in_grace_ms=20,
    )
    mgr = AudioDeviceManager()
    try:
        with (
            patch("codewhisper.speech.audio_io.sd.OutputStream", _FakeOutStream),
            patch("codewhisper.speech.audio_io.sd.InputStream", _WarmFakeInStream),
            patch("codewhisper.speech.audio_io.sd.query_devices", return_value={"max_output_channels": 1}),
        ):
            # Turn 1: play_wav_with_barge_in opens the persistent mic once and keeps it open after playback.
            completed, barged = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)
            assert completed is True
            assert barged is None
            assert len(created_streams) == 1
            warm_stream = created_streams[0]
            assert warm_stream.closed is False
            assert warm_stream.active is True

            # Turn 1 LISTEN: record_utterance reuses the exact same warm InputStream (no 2nd open!).
            def _feed_utterance() -> None:
                time.sleep(0.015)
                warm_stream.cb(quiet_chunk, 480, None, None)
                for _ in range(4):
                    warm_stream.cb(loud_chunk, 480, None, None)
                    time.sleep(0.006)
                for _ in range(10):
                    warm_stream.cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            feeder = threading.Thread(target=_feed_utterance, daemon=True)
            feeder.start()
            rec_wav, rec_status = mgr.record_utterance(threading.Event(), cfg)
            feeder.join(timeout=1.0)

            assert rec_status == "ok"
            assert rec_wav is not None
            assert len(created_streams) == 1  # Reused warm stream without reopening!
            assert warm_stream.closed is False

            # Idle timer automatically closes the warm mic after persistent_mic_idle_sec.
            deadline = time.monotonic() + 1.0
            while not warm_stream.closed and time.monotonic() < deadline:
                time.sleep(0.02)
            assert warm_stream.closed is True
            assert warm_stream.aborted is True

            # Next turn cleanly opens a fresh persistent stream, and close() shuts it down immediately.
            completed2, _ = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)
            assert completed2 is True
            assert len(created_streams) == 2
            assert created_streams[1].closed is False

            mgr.close()
            assert created_streams[1].closed is True
            assert created_streams[1].aborted is True

            # Re-initializing PortAudio closes any active warm mic BEFORE sd._terminate().
            completed3, _ = mgr.play_wav_with_barge_in(wav_bytes, threading.Event(), cfg)
            assert completed3 is True
            assert len(created_streams) == 3
            events: list[str] = []
            orig_close = created_streams[2].close

            def _tracked_close() -> None:
                events.append("mic_close")
                orig_close()

            created_streams[2].close = _tracked_close
            with (
                patch("codewhisper.speech.audio_io.sd._terminate", side_effect=lambda: events.append("pa_term")),
                patch("codewhisper.speech.audio_io.sd._initialize", side_effect=lambda: events.append("pa_init")),
            ):
                mgr._reinitialize_portaudio()
            assert events == ["mic_close", "pa_term", "pa_init"]
    finally:
        mgr.close()


def test_close_idle_persistent_mic_rearms_when_io_lock_contended_and_closes_once_free() -> None:
    """When _io_lock is held by a non-mic op during idle timer firing, _close_idle_persistent_mic
    re-arms a retry timer and closes the stream once contention clears."""

    class _FakeWarmStream:
        def __init__(self) -> None:
            self.active = True
            self.aborted = False
            self.closed = False

        def abort(self) -> None:
            self.aborted = True
            self.active = False

        def close(self) -> None:
            self.closed = True
            self.active = False

    mgr = AudioDeviceManager()
    mgr._mic_idle_retry_sec = 0.06
    warm_stream = _FakeWarmStream()
    mgr._persistent_in_stream = warm_stream
    mgr._active_mic_queue = None

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_io_lock() -> None:
        with mgr._io_lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_io_lock, daemon=True)
    try:
        holder.start()
        assert lock_acquired.wait(timeout=1.0)

        # Invoke idle callback while _io_lock is held by another thread
        mgr._close_idle_persistent_mic()
        assert warm_stream.closed is False
        assert mgr._mic_idle_timer is not None

        # Release contention -> retry timer must fire and close the warm stream automatically
        release_lock.set()
        holder.join(timeout=1.0)

        deadline = time.monotonic() + 1.0
        while not warm_stream.closed and time.monotonic() < deadline:
            time.sleep(0.01)

        assert warm_stream.closed is True
        assert warm_stream.aborted is True
        assert mgr._persistent_in_stream is None
    finally:
        release_lock.set()
        holder.join(timeout=1.0)
        mgr.close()


def test_record_utterance_persistent_mic_resets_no_speech_timeout_after_slow_stream_open() -> None:
    """Cold MME startup delay inside _acquire_mic_queue must not eat into no_speech_timeout_sec."""
    loud_chunk = np.full((480, 1), 6500, dtype="<i2")
    silent_chunk = np.zeros((480, 1), dtype="<i2")

    class _SlowOpenInStream:
        def __init__(self, **kwargs: Any) -> None:
            self._cb = kwargs["callback"]
            self.active = False

        def start(self) -> None:
            # Exceed no_speech_timeout_sec (0.12s) during cold stream startup
            time.sleep(0.18)
            self.active = True

            def _feed() -> None:
                time.sleep(0.03)
                for _ in range(4):
                    self._cb(loud_chunk, 480, None, None)
                    time.sleep(0.006)
                for _ in range(8):
                    self._cb(silent_chunk, 480, None, None)
                    time.sleep(0.01)

            threading.Thread(target=_feed, daemon=True).start()

        def abort(self) -> None:
            self.active = False

        def close(self) -> None:
            self.active = False

    cfg = AudioSettings(
        sample_rate=16000,
        channels=1,
        chunk_ms=30,
        vad_energy_threshold=0.012,
        silence_timeout_sec=0.05,
        no_speech_timeout_sec=0.12,
        max_utterance_sec=2.0,
        pre_roll_ms=60,
        persistent_mic=True,
        persistent_mic_idle_sec=5.0,
    )
    mgr = AudioDeviceManager()
    try:
        with patch("codewhisper.speech.audio_io.sd.InputStream", _SlowOpenInStream):
            wav_out, status = mgr.record_utterance(threading.Event(), cfg)
        assert status == "ok"
        assert wav_out is not None
    finally:
        mgr.close()


def test_azure_build_tts_ssml_supports_style_and_role_with_xml_escaping() -> None:
    import xml.etree.ElementTree as ET  # noqa: PLC0415

    # Both style and role
    ssml_both = AzureSpeechProvider._build_tts_ssml(
        text='Say "hi" & smile',
        voice="zh-CN-XiaomoNeural",
        style="cheerful",
        role="Girl",
        rate="+5%",
    )
    assert '<mstts:express-as style="cheerful" role="Girl">' in ssml_both
    assert '<prosody rate="+5%">' in ssml_both
    root = ET.fromstring(ssml_both)
    express = root.find(".//{https://www.w3.org/2001/mstts}express-as")
    assert express is not None
    assert express.attrib == {"style": "cheerful", "role": "Girl"}

    # Role only (empty style)
    ssml_role_only = AzureSpeechProvider._build_tts_ssml(
        text="Hello",
        voice="zh-CN-XiaomoNeural",
        style="",
        role="YoungAdultFemale",
        rate="+0%",
    )
    assert '<mstts:express-as role="YoungAdultFemale">' in ssml_role_only
    assert "style=" not in ssml_role_only
    assert "<prosody" not in ssml_role_only

    # Escapes quotes/special chars in style & role attributes
    ssml_esc = AzureSpeechProvider._build_tts_ssml(
        text="Safe",
        voice="en-US-Ava:DragonHDV3Neural",
        style='warm"friendly',
        role="Mentor&Coach",
        rate="+5%",
    )
    root_esc = ET.fromstring(ssml_esc)
    express_esc = root_esc.find(".//{https://www.w3.org/2001/mstts}express-as")
    assert express_esc is not None
    assert express_esc.attrib["style"] == 'warm"friendly'
    assert express_esc.attrib["role"] == "Mentor&Coach"


@pytest.mark.asyncio
async def test_azure_rest_tts_uses_24khz_default_dynamic_hot_switch_and_3tuple_unstyled_cache() -> None:
    wav_ok = generate_chime_wav(duration_ms=30)
    cfg = AzureSpeechSettings(region="eastus2", use_fast_rest=True)
    assert cfg.default_voice == "en-US-Ava:DragonHDV3Neural"
    assert cfg.coach_voice == "en-US-Ava:DragonHDV3Neural"
    assert cfg.tts_output_format == "riff-24khz-16bit-mono-pcm"
    assert cfg.voice_style == ""
    assert cfg.voice_role == ""
    assert cfg.speech_rate == "+5%"

    resolver = AzureSpeechKeyResolver(cfg)
    resolver.get_auth_material = AsyncMock(return_value=("tok-24k", None))  # type: ignore[method-assign]
    provider = AzureSpeechProvider(cfg, key_resolver=resolver)

    sent: list[tuple[str, dict[str, str]]] = []
    responses: list[Any] = [
        MagicMock(status_code=200, content=wav_ok),  # default 24kHz Ava
        MagicMock(status_code=400, content=b"Unsupported role"),  # Xiaomo style+bad role -> 400
        MagicMock(status_code=200, content=wav_ok),  # plain retry -> 200
        MagicMock(status_code=200, content=wav_ok),  # cached (voice, style, bad role) skips express-as
        MagicMock(status_code=200, content=wav_ok),  # hot-switched new role tries express-as again
    ]

    async def _fake_post(url: str, *, content: bytes = b"", headers: dict[str, str] | None = None, **kwargs: Any) -> Any:
        _ = url, kwargs
        sent.append((content.decode("utf-8"), dict(headers or {})))
        return responses.pop(0)

    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=_fake_post)
    fake_client.aclose = AsyncMock()
    provider._http_client = fake_client

    # 1. Default 24kHz output header & HD V3 default voice
    out1 = await provider.synthesize_wav("Hi Ava")
    assert out1 == wav_ok
    assert sent[0][1]["X-Microsoft-OutputFormat"] == "riff-24khz-16bit-mono-pcm"
    assert 'name="en-US-Ava:DragonHDV3Neural"' in sent[0][0]
    assert '<prosody rate="+5%">' in sent[0][0]
    assert "<mstts:express-as" not in sent[0][0]

    # 2. Hot-switch config in-place (style + role + custom rate) -> takes effect immediately on next call
    cfg.voice_style = "cheerful"
    cfg.voice_role = "BadRole"
    cfg.speech_rate = "+10%"
    out2 = await provider.synthesize_wav("Try role", voice="zh-CN-XiaomoNeural")
    assert out2 == wav_ok
    assert ('zh-CN-XiaomoNeural', 'cheerful', 'BadRole') in provider._unstyled_voices
    assert '<mstts:express-as style="cheerful" role="BadRole">' in sent[1][0]
    assert '<prosody rate="+10%">' in sent[1][0]
    assert "<mstts:express-as" not in sent[2][0]

    # 3. Same (voice, style, BadRole) hits 3-tuple cache (skips 400 roundtrip)
    out3 = await provider.synthesize_wav("Cached skip", voice="zh-CN-XiaomoNeural")
    assert out3 == wav_ok
    assert "<mstts:express-as" not in sent[3][0]

    # 4. Changing role to "Girl" is a distinct 3-tuple so express-as is sent again
    cfg.voice_role = "Girl"
    out4 = await provider.synthesize_wav("Valid role", voice="zh-CN-XiaomoNeural")
    assert out4 == wav_ok
    assert '<mstts:express-as style="cheerful" role="Girl">' in sent[4][0]

    await provider.aclose()


def test_azure_sdk_fallback_maps_24khz_and_16khz_output_format() -> None:
    import azure.cognitiveservices.speech as speechsdk  # noqa: PLC0415

    recorded_formats: list[Any] = []
    recorded_ssml: list[str] = []
    recorded_text: list[str] = []

    class _FakeSpeechConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.speech_synthesis_voice_name = ""

        def set_speech_synthesis_output_format(self, fmt: Any) -> None:
            recorded_formats.append(fmt)

    class _FakeResult:
        reason = speechsdk.ResultReason.SynthesizingAudioCompleted
        audio_data = generate_chime_wav(duration_ms=25)

    class _FakeFuture:
        def get(self) -> Any:
            return _FakeResult()

    class _FakeSynthesizer:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def speak_text_async(self, text: str) -> Any:
            recorded_text.append(text)
            return _FakeFuture()

        def speak_ssml_async(self, ssml: str) -> Any:
            recorded_ssml.append(ssml)
            return _FakeFuture()

    with (
        patch.object(speechsdk, "SpeechConfig", _FakeSpeechConfig),
        patch.object(speechsdk, "SpeechSynthesizer", _FakeSynthesizer),
    ):
        cfg_24 = AzureSpeechSettings(
            region="eastus2",
            tts_output_format="riff-24khz-16bit-mono-pcm",
            voice_style="cheerful",
            voice_role="Girl",
            speech_rate="+5%",
        )
        p24 = AzureSpeechProvider(cfg_24)
        wav24 = p24._synthesize_sync("hello", "zh-CN-XiaomoNeural", "tok", None)
        assert wav24[:4] == b"RIFF"

        cfg_16 = AzureSpeechSettings(
            region="eastus2",
            tts_output_format="riff-16khz-16bit-mono-pcm",
            voice_style="",
            voice_role="",
            speech_rate="+0%",
        )
        p16 = AzureSpeechProvider(cfg_16)
        wav16 = p16._synthesize_sync("hello", "en-US-Ava:DragonHDV3Neural", "tok", None)
        assert wav16[:4] == b"RIFF"

    assert recorded_formats == [
        speechsdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm,
        speechsdk.SpeechSynthesisOutputFormat.Riff16Khz16BitMonoPcm,
    ]
    assert len(recorded_ssml) == 1
    assert 'style="cheerful" role="Girl"' in recorded_ssml[0]
    assert '<prosody rate="+5%">' in recorded_ssml[0]
    assert recorded_text == ["hello"]


