"""Zero-cloud SFI-safe local speech fallback provider (Windows SAPI5 via pyttsx3)."""

from __future__ import annotations

import asyncio
import logging
import tempfile
import threading
from pathlib import Path

from codewhisper.models import RecognitionResult
from codewhisper.speech.audio_io import generate_chime_wav, pcm_to_wav, resample_pcm_16k_mono, wav_to_pcm
from codewhisper.speech.base import SpeechProvider

logger = logging.getLogger(__name__)


class LocalFallbackProvider(SpeechProvider):
    """SFI-safe offline speech provider using Windows SAPI5 (pyttsx3) for TTS.

    Used automatically for corporate workspaces (default-deny SFI guard) and when
    personal Azure Speech F0 hits quota limits (429) or is offline.
    """

    name: str = "local_fallback"

    def __init__(self) -> None:
        # COM / SAPI5 is apartment-threaded; serialize all pyttsx3 calls on one lock.
        self._tts_lock = threading.Lock()

    def _normalize_wav_16k_mono(self, raw_wav: bytes) -> bytes | None:
        """Validate WAV payload has non-empty PCM frames and normalize to 16 kHz mono."""
        try:
            pcm, sr, ch = wav_to_pcm(raw_wav)
        except Exception:
            return None
        if not pcm:
            return None
        if sr != 16000 or ch != 1:
            pcm = resample_pcm_16k_mono(pcm, sample_rate=sr, channels=ch)
            return pcm_to_wav(pcm, sample_rate=16000, channels=1)
        return raw_wav

    def _synthesize_pyttsx3_to_file(self, text: str, wav_path: Path, voice: str | None) -> bytes | None:
        import pyttsx3  # noqa: PLC0415

        engine = None
        try:
            engine = pyttsx3.init()
            if voice:
                try:
                    voices = engine.getProperty("voices") or []
                    voice_lower = voice.lower()
                    for v in voices:
                        vid = str(getattr(v, "id", "")).lower()
                        vname = str(getattr(v, "name", "")).lower()
                        if voice_lower in vid or voice_lower in vname:
                            engine.setProperty("voice", v.id)
                            break
                except Exception:
                    pass
            engine.save_to_file(text, str(wav_path))
            engine.runAndWait()
            if wav_path.is_file() and wav_path.stat().st_size > 46:
                return self._normalize_wav_16k_mono(wav_path.read_bytes())
        finally:
            if engine is not None:
                try:
                    engine.stop()
                except Exception:
                    pass
        return None

    def _synthesize_sapi5_com_to_file(self, text: str, wav_path: Path, voice: str | None) -> bytes | None:
        """Fallback directly to SAPI5 COM SpVoice + SpFileStream (synchronous Speak).

        Works around pyttsx3 2.98+ SAPI5Driver.save_to_file bug where `stream.close()`
        (lowercase) leaves an empty 46-byte WAV header on Windows.
        """
        import comtypes  # noqa: PLC0415
        import comtypes.client  # noqa: PLC0415

        comtypes.CoInitialize()
        stream = None
        try:
            sp_voice = comtypes.client.CreateObject("SAPI.SpVoice")
            if voice:
                try:
                    voice_lower = voice.lower()
                    tokens = sp_voice.GetVoices()
                    for i in range(tokens.Count):
                        tok = tokens.Item(i)
                        if voice_lower in str(tok.Id).lower() or voice_lower in str(tok.GetDescription()).lower():
                            sp_voice.Voice = tok
                            break
                except Exception:
                    pass
            stream = comtypes.client.CreateObject("SAPI.SpFileStream")
            stream.Open(str(wav_path), 3)  # SSFMCreateForWrite = 3
            sp_voice.AudioOutputStream = stream
            sp_voice.Speak(text, 0)  # SVSFDefault = 0 (synchronous)
            stream.Close()
            stream = None
            if wav_path.is_file() and wav_path.stat().st_size > 46:
                return self._normalize_wav_16k_mono(wav_path.read_bytes())
        finally:
            if stream is not None:
                try:
                    stream.Close()
                except Exception:
                    pass
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
        return None

    def _synthesize_sync(self, text: str, voice: str | None = None) -> bytes:
        cleaned = (text or "").strip()
        if not cleaned:
            return generate_chime_wav(freq_hz=660.0, duration_ms=80)

        with self._tts_lock:
            try:
                with tempfile.TemporaryDirectory(prefix="cw_sapi_") as tmp_dir:
                    wav_path = Path(tmp_dir) / "tts.wav"
                    try:
                        wav = self._synthesize_pyttsx3_to_file(cleaned, wav_path, voice)
                        if wav:
                            return wav
                    except Exception as exc:
                        logger.debug("pyttsx3 save_to_file failed (%s); trying direct SAPI5 COM", exc)

                    sapi_path = Path(tmp_dir) / "tts_com.wav"
                    try:
                        wav = self._synthesize_sapi5_com_to_file(cleaned, sapi_path, voice)
                        if wav:
                            return wav
                    except Exception as exc:
                        logger.warning("Direct SAPI5 COM synthesis failed (%s); returning fallback chime", exc)

                    logger.warning("SAPI5 produced empty WAV file; returning fallback chime WAV")
                    return generate_chime_wav(freq_hz=660.0, duration_ms=100)
            except Exception as exc:
                logger.warning("Local SAPI5 TTS failed (%s); returning fallback chime WAV", exc)
                return generate_chime_wav(freq_hz=660.0, duration_ms=100)

    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        """Synthesize text offline via Windows SAPI5 (pyttsx3) without cloud calls."""
        return await asyncio.to_thread(self._synthesize_sync, text, voice)

    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        """Refuse cloud STT in local fallback mode with an explicit compliance message."""
        _ = wav_bytes, language, coach_mode
        return RecognitionResult(
            status="unsupported",
            provider="local_fallback",
            error=(
                "Personal Azure Speech is disabled for this workspace (SFI guard) "
                "and no corporate/offline STT engine is configured."
            ),
        )
