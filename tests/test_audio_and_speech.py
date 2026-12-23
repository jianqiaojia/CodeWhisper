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
