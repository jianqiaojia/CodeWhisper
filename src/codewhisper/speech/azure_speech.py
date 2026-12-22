"""Azure AI Speech F0 provider (in-memory PCM streams, STS token auth, F0 concurrency guard)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from typing import Any

import httpx

from codewhisper.config import AzureSpeechSettings
from codewhisper.models import PronunciationScore, RecognitionResult
from codewhisper.speech.audio_io import resample_pcm_16k_mono, wav_to_pcm
from codewhisper.speech.base import SpeechProvider

logger = logging.getLogger(__name__)


class AzureSpeechError(RuntimeError):
    """Base error for Azure AI Speech failures."""


class AzureSpeechQuotaError(AzureSpeechError):
    """Raised on Azure Speech HTTP 429 / quota / throttling or unrecoverable auth failure."""


def _is_quota_or_throttle(message: str) -> bool:
    lower = (message or "").lower()
    return any(
        token in lower
        for token in (
            "429",
            "toomanyrequests",
            "too many requests",
            "quota",
            "throttl",
            "rate limit",
            "exceeded",
        )
    )


def _is_auth_error(message: str) -> bool:
    lower = (message or "").lower()
    return any(
        token in lower
        for token in (
            "401",
            "403",
            "unauthorized",
            "authentication",
            "invalid subscription",
            "token expired",
            "access denied",
        )
    )


def _is_prosody_unsupported_error(message: str) -> bool:
    lower = (message or "").lower()
    return "prosody" in lower or ("not supported" in lower and "pronunciation" in lower)


class AzureSpeechKeyResolver:
    """Resolves Azure Speech credentials strictly in memory and exchanges them for STS tokens.

    Priority:
      1. `AZURE_SPEECH_KEY` environment variable.
      2. Isolated `az cognitiveservices account keys list` subprocess (only when
         `azure_config_dir`, `subscription_id`, `resource_group`, and `account_name` are set).

    Never writes keys or tokens to disk and never logs secret values.
    """

    def __init__(self, cfg: AzureSpeechSettings) -> None:
        self._cfg = cfg
        self._lock = asyncio.Lock()
        self._subscription_key: str | None = None
        self._sts_token: str | None = None
        self._sts_expires_at: float = 0.0

    def has_credentials(self) -> bool:
        """Return True if an in-memory key or fresh STS token is already available."""
        if self._sts_token and time.monotonic() < self._sts_expires_at:
            return True
        return bool(self._subscription_key or os.environ.get("AZURE_SPEECH_KEY", "").strip())

    def invalidate_token(self) -> None:
        """Force the next credential request to refresh the STS token."""
        self._sts_token = None
        self._sts_expires_at = 0.0

    def invalidate_all(self) -> None:
        """Clear both cached STS token and cached subscription key."""
        self._sts_token = None
        self._sts_expires_at = 0.0
        self._subscription_key = None

    async def resolve_key(self, *, force_refresh: bool = False) -> str:
        """Resolve the Azure Speech subscription key strictly in memory."""
        async with self._lock:
            return await self._resolve_key_locked(force_refresh=force_refresh)

    async def _resolve_key_locked(self, *, force_refresh: bool = False) -> str:
        if not force_refresh and self._subscription_key:
            return self._subscription_key

        env_key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
        if env_key:
            self._subscription_key = env_key
            return env_key

        if not (
            self._cfg.azure_config_dir
            and self._cfg.subscription_id
            and self._cfg.resource_group
            and self._cfg.account_name
        ):
            raise AzureSpeechError(
                "Azure Speech key unavailable: set AZURE_SPEECH_KEY or configure "
                "azure_config_dir, subscription_id, resource_group, and account_name."
            )

        az_bin = shutil.which("az.cmd") or shutil.which("az")
        if not az_bin:
            raise AzureSpeechError("Azure CLI ('az') not found on PATH for key resolution.")

        sub_env = dict(os.environ)
        sub_env["AZURE_CONFIG_DIR"] = os.path.expandvars(os.path.expanduser(self._cfg.azure_config_dir))

        cmd = [
            az_bin,
            "cognitiveservices",
            "account",
            "keys",
            "list",
            "--subscription",
            self._cfg.subscription_id,
            "-g",
            self._cfg.resource_group,
            "-n",
            self._cfg.account_name,
            "--query",
            "key1",
            "-o",
            "tsv",
        ]
        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=sub_env,
                creationflags=creationflags,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except asyncio.TimeoutError as exc:
            raise AzureSpeechError("Timed out resolving Azure Speech key via az CLI.") from exc
        except OSError as exc:
            raise AzureSpeechError(f"Failed to invoke az CLI for Azure Speech key: {exc}") from exc

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise AzureSpeechError(
                f"az CLI key resolution failed (rc={proc.returncode}): {err_msg[:240]}"
            )

        key = stdout.decode("utf-8", errors="replace").strip()
        if not key:
            raise AzureSpeechError("az CLI returned an empty Azure Speech key.")

        self._subscription_key = key
        logger.info("Resolved Azure Speech subscription key in memory for region=%s", self._cfg.region)
        return key

    async def get_auth_material(self, *, force_refresh: bool = False) -> tuple[str | None, str | None]:
        """Return `(sts_auth_token, subscription_key)` preferring a fresh STS bearer token.

        Exchanges the subscription key for a 10-minute STS token (refreshed every
        `cfg.sts_refresh_sec`, default 480s). Falls back to `(None, subscription_key)` if
        STS token exchange fails transiently.
        """
        async with self._lock:
            now = time.monotonic()
            if not force_refresh and self._sts_token and now < self._sts_expires_at:
                return self._sts_token, None

            key = await self._resolve_key_locked(force_refresh=force_refresh)
            sts_url = f"https://{self._cfg.region}.api.cognitive.microsoft.com/sts/v1.0/issueToken"
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        sts_url,
                        headers={
                            "Ocp-Apim-Subscription-Key": key,
                            "Content-Length": "0",
                        },
                    )
                if resp.status_code == 200 and resp.text.strip():
                    token = resp.text.strip()
                    refresh_sec = max(60, min(540, int(self._cfg.sts_refresh_sec)))
                    self._sts_token = token
                    self._sts_expires_at = time.monotonic() + refresh_sec
                    logger.debug("Refreshed Azure Speech STS token (ttl=%ds)", refresh_sec)
                    return token, None
                if resp.status_code == 429:
                    raise AzureSpeechQuotaError("Azure Speech STS endpoint returned HTTP 429.")
                logger.warning(
                    "Azure Speech STS exchange returned HTTP %s; falling back to subscription key",
                    resp.status_code,
                )
            except AzureSpeechQuotaError:
                raise
            except Exception as exc:
                logger.warning(
                    "Azure Speech STS exchange failed (%s); falling back to subscription key",
                    exc,
                )

            return None, key


class AzureSpeechProvider(SpeechProvider):
    """Azure AI Speech provider using in-memory PCM streams and strict F0 concurrency control."""

    name: str = "azure_personal_f0"

    def __init__(
        self,
        cfg: AzureSpeechSettings,
        *,
        key_resolver: AzureSpeechKeyResolver | None = None,
        concurrency_semaphore: asyncio.Semaphore | None = None,
        tts_timeout_sec: float = 20.0,
        stt_timeout_sec: float = 30.0,
    ) -> None:
        self._cfg = cfg
        self._resolver = key_resolver or AzureSpeechKeyResolver(cfg)
        # Shared semaphore enforces Azure Speech F0 concurrency = 1 across TTS and STT.
        self._semaphore = concurrency_semaphore or asyncio.Semaphore(1)
        self._tts_timeout_sec = max(0.05, float(tts_timeout_sec))
        self._stt_timeout_sec = max(0.05, float(stt_timeout_sec))
        self._ready = False

    def is_ready(self) -> bool:
        return self._ready or self._resolver.has_credentials()

    async def warm_up(self) -> None:
        """Asynchronously warm up key & STS token at Hub startup."""
        try:
            await self._resolver.get_auth_material()
            self._ready = True
            logger.info("AzureSpeechProvider warmed up for region=%s", self._cfg.region)
        except Exception as exc:
            self._ready = False
            logger.warning("AzureSpeechProvider warm-up failed (will retry lazily): %s", exc)

    def _build_speech_config(self, auth_token: str | None, subscription_key: str | None) -> Any:
        import azure.cognitiveservices.speech as speechsdk  # noqa: PLC0415

        if auth_token:
            return speechsdk.SpeechConfig(auth_token=auth_token, region=self._cfg.region)
        if subscription_key:
            return speechsdk.SpeechConfig(subscription=subscription_key, region=self._cfg.region)
        raise AzureSpeechError("No Azure Speech authentication material provided.")

    def _synthesize_sync(
        self,
        text: str,
        voice: str,
        auth_token: str | None,
        subscription_key: str | None,
    ) -> bytes:
        import azure.cognitiveservices.speech as speechsdk  # noqa: PLC0415

        speech_config = self._build_speech_config(auth_token, subscription_key)
        speech_config.speech_synthesis_voice_name = voice
        speech_config.set_speech_synthesis_output_format(
            speechsdk.SpeechSynthesisOutputFormat.Riff16Khz16BitMonoPcm
        )
        # audio_config=None guarantees pure in-memory synthesis (never opens default speaker).
        synthesizer: Any = None
        try:
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=None)
            result = synthesizer.speak_text_async(text).get()

            if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
                audio_data = bytes(result.audio_data or b"")
                if not audio_data:
                    raise AzureSpeechError("Azure Speech synthesis completed with empty audio payload.")
                return audio_data

            if result.reason == speechsdk.ResultReason.Canceled:
                details = result.cancellation_details
                err_msg = f"reason={details.reason}, code={details.error_code}, details={details.error_details}"
                if _is_quota_or_throttle(err_msg):
                    raise AzureSpeechQuotaError(f"Azure Speech TTS throttled/quota exceeded: {err_msg}")
                raise AzureSpeechError(f"Azure Speech TTS canceled: {err_msg}")

            raise AzureSpeechError(f"Azure Speech TTS unexpected result reason: {result.reason}")
        finally:
            if synthesizer is not None:
                del synthesizer

    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        """Synthesize text into 16 kHz / 16-bit / mono PCM WAV bytes via Azure Neural TTS."""
        selected_voice = voice or self._cfg.default_voice
        async with self._semaphore:
            last_error: Exception | None = None
            for attempt in range(2):
                auth_token, sub_key = await self._resolver.get_auth_material(
                    force_refresh=(attempt > 0)
                )
                try:
                    wav = await asyncio.wait_for(
                        asyncio.to_thread(
                            self._synthesize_sync,
                            text,
                            selected_voice,
                            auth_token,
                            sub_key,
                        ),
                        timeout=self._tts_timeout_sec,
                    )
                    self._ready = True
                    return wav
                except asyncio.TimeoutError as exc:
                    raise TimeoutError(
                        f"Azure Speech TTS timed out after {self._tts_timeout_sec:.1f}s"
                    ) from exc
                except AzureSpeechQuotaError as exc:
                    last_error = exc
                    if attempt == 0:
                        logger.warning("Azure Speech TTS 429/quota hit; backing off briefly before retry")
                        await asyncio.sleep(0.6)
                        continue
                    raise
                except AzureSpeechError as exc:
                    last_error = exc
                    if attempt == 0 and _is_auth_error(str(exc)):
                        logger.warning("Azure Speech TTS auth error; refreshing STS token once")
                        self._resolver.invalidate_token()
                        continue
                    raise

            assert last_error is not None
            raise last_error

    def _extract_pronunciation_from_result(
        self,
        result: Any,
        speechsdk: Any,
    ) -> tuple[PronunciationScore | None, list[str]]:
        """Extract pronunciation metrics and flagged words (accuracy < 75) from one SDK result."""
        try:
            pa_result = speechsdk.PronunciationAssessmentResult(result)
        except Exception as exc:
            logger.debug("PronunciationAssessmentResult unavailable on segment: %s", exc)
            return None, []

        flagged_words: list[str] = []
        words = getattr(pa_result, "words", None) or []
        for word_item in words:
            word_text = str(getattr(word_item, "word", "") or "").strip()
            acc = getattr(word_item, "accuracy_score", None)
            if word_text and acc is not None and float(acc) < 75.0:
                flagged_words.append(word_text)

        # Fallback: parse detailed JSON if SDK `.words` attribute is empty.
        if not flagged_words:
            try:
                raw_json = result.properties.get(
                    speechsdk.PropertyId.SpeechServiceResponse_JsonResult,
                    "",
                )
                if raw_json:
                    payload = json.loads(raw_json)
                    nbest = payload.get("NBest") or []
                    if nbest and isinstance(nbest[0], dict):
                        for w in nbest[0].get("Words") or []:
                            w_text = str(w.get("Word", "")).strip()
                            w_acc = (w.get("PronunciationAssessment") or {}).get("AccuracyScore")
                            if w_text and w_acc is not None and float(w_acc) < 75.0:
                                flagged_words.append(w_text)
            except Exception:
                pass

        prosody_raw = getattr(pa_result, "prosody_score", None)
        prosody_val: float | None = None
        if prosody_raw is not None:
            try:
                f_val = float(prosody_raw)
                if f_val >= 0.0:
                    prosody_val = f_val
            except (TypeError, ValueError):
                prosody_val = None

        score = PronunciationScore(
            accuracy=float(getattr(pa_result, "accuracy_score", 0.0) or 0.0),
            fluency=float(getattr(pa_result, "fluency_score", 0.0) or 0.0),
            completeness=float(getattr(pa_result, "completeness_score", 0.0) or 0.0),
            prosody=prosody_val,
            pronunciation=float(getattr(pa_result, "pronunciation_score", 0.0) or 0.0),
            flagged_words=flagged_words,
        )
        return score, flagged_words

    def _aggregate_pronunciation(
        self,
        scores: list[PronunciationScore],
    ) -> PronunciationScore | None:
        if not scores:
            return None
        n = float(len(scores))
        prosody_vals = [s.prosody for s in scores if s.prosody is not None]
        flagged_unique: list[str] = []
        seen: set[str] = set()
        for s in scores:
            for w in s.flagged_words:
                key = w.lower()
                if key not in seen:
                    seen.add(key)
                    flagged_unique.append(w)
        return PronunciationScore(
            accuracy=round(sum(s.accuracy for s in scores) / n, 1),
            fluency=round(sum(s.fluency for s in scores) / n, 1),
            completeness=round(sum(s.completeness for s in scores) / n, 1),
            prosody=round(sum(prosody_vals) / len(prosody_vals), 1) if prosody_vals else None,
            pronunciation=round(sum(s.pronunciation for s in scores) / n, 1),
            flagged_words=flagged_unique,
        )

    def _recognize_once_continuous_sync(
        self,
        pcm_16k_mono: bytes,
        *,
        language: str,
        coach_mode: bool,
        enable_prosody: bool,
        auth_token: str | None,
        subscription_key: str | None,
        timeout_sec: float = 25.0,
    ) -> RecognitionResult:
        import azure.cognitiveservices.speech as speechsdk  # noqa: PLC0415

        speech_config = self._build_speech_config(auth_token, subscription_key)
        stream_format = speechsdk.audio.AudioStreamFormat(
            samples_per_second=16000,
            bits_per_sample=16,
            channels=1,
        )
        push_stream = speechsdk.audio.PushAudioInputStream(stream_format=stream_format)
        push_stream.write(pcm_16k_mono)
        push_stream.close()
        audio_config = speechsdk.audio.AudioConfig(stream=push_stream)

        # CRITICAL SDK RULE: decouple Pronunciation Assessment from AutoDetectSourceLanguageConfig.
        use_auto_detect = (not coach_mode) and (language == "auto")
        if use_auto_detect:
            languages = self._cfg.bilingual_languages or ["zh-CN", "en-US"]
            auto_cfg = speechsdk.languageconfig.AutoDetectSourceLanguageConfig(languages=languages)
            recognizer = speechsdk.SpeechRecognizer(
                speech_config=speech_config,
                auto_detect_source_language_config=auto_cfg,
                audio_config=audio_config,
            )
            fixed_language = ""
        else:
            fixed_language = "en-US" if coach_mode else language
            speech_config.speech_recognition_language = fixed_language
            recognizer = speechsdk.SpeechRecognizer(
                speech_config=speech_config,
                audio_config=audio_config,
            )
            if coach_mode:
                pa_cfg = speechsdk.PronunciationAssessmentConfig(
                    reference_text="",
                    grading_system=speechsdk.PronunciationAssessmentGradingSystem.HundredMark,
                    granularity=speechsdk.PronunciationAssessmentGranularity.Phoneme,
                    enable_miscue=False,
                )
                if enable_prosody and hasattr(pa_cfg, "enable_prosody_assessment"):
                    try:
                        pa_cfg.enable_prosody_assessment()
                    except Exception as exc:
                        logger.debug("Prosody assessment could not be enabled: %s", exc)
                pa_cfg.apply_to(recognizer)

        done_event = threading.Event()
        state_lock = threading.Lock()
        segments: list[str] = []
        detected_languages: list[str] = []
        pa_scores: list[PronunciationScore] = []
        cancel_error: dict[str, str] = {}

        def _on_recognized(evt: Any) -> None:
            res = evt.result
            if res.reason == speechsdk.ResultReason.RecognizedSpeech:
                text_seg = (res.text or "").strip()
                lang_seg = ""
                if use_auto_detect:
                    try:
                        auto_res = speechsdk.AutoDetectSourceLanguageResult(res)
                        if auto_res.language:
                            lang_seg = str(auto_res.language)
                    except Exception:
                        pass
                elif fixed_language:
                    lang_seg = fixed_language

                score: PronunciationScore | None = None
                if coach_mode:
                    score, _ = self._extract_pronunciation_from_result(res, speechsdk)

                with state_lock:
                    if text_seg:
                        segments.append(text_seg)
                    if lang_seg:
                        detected_languages.append(lang_seg)
                    if score is not None:
                        pa_scores.append(score)

        def _on_canceled(evt: Any) -> None:
            details = evt.cancellation_details
            if details.reason == speechsdk.CancellationReason.Error:
                with state_lock:
                    cancel_error["msg"] = (
                        f"reason={details.reason}, code={details.error_code}, "
                        f"details={details.error_details}"
                    )
            done_event.set()

        def _on_session_stopped(evt: Any) -> None:
            _ = evt
            done_event.set()

        recognizer.recognized.connect(_on_recognized)
        recognizer.canceled.connect(_on_canceled)
        recognizer.session_stopped.connect(_on_session_stopped)

        finished = False
        try:
            recognizer.start_continuous_recognition_async().get()
            finished = done_event.wait(timeout=timeout_sec)
        finally:
            for signal in (recognizer.recognized, recognizer.canceled, recognizer.session_stopped):
                try:
                    signal.disconnect_all()
                except Exception:
                    pass

            rec_to_stop = recognizer

            def _stop_recognizer() -> None:
                try:
                    rec_to_stop.stop_continuous_recognition_async().get()
                except Exception:
                    pass

            stop_thread = threading.Thread(
                target=_stop_recognizer,
                name="azure-stt-stop",
                daemon=True,
            )
            stop_thread.start()
            stop_thread.join(timeout=3.0)
            if stop_thread.is_alive():
                logger.warning("Timed out waiting for Azure STT stop_continuous_recognition_async")
            del rec_to_stop
            del recognizer

        with state_lock:
            cancel_msg = cancel_error.get("msg")
            segments_snapshot = list(segments)
            languages_snapshot = list(detected_languages)
            scores_snapshot = list(pa_scores)

        if cancel_msg is not None:
            if _is_quota_or_throttle(cancel_msg):
                raise AzureSpeechQuotaError(f"Azure Speech STT throttled/quota exceeded: {cancel_msg}")
            raise AzureSpeechError(f"Azure Speech STT canceled: {cancel_msg}")

        full_text = " ".join(segments_snapshot).strip()
        detected_lang = languages_snapshot[0] if languages_snapshot else fixed_language

        if not full_text:
            if not finished:
                return RecognitionResult(
                    status="error",
                    provider=self.name,
                    detected_language=detected_lang,
                    error=f"Azure Speech STT timed out after {timeout_sec:.0f}s",
                )
            return RecognitionResult(
                status="silence",
                provider=self.name,
                detected_language=detected_lang,
            )

        return RecognitionResult(
            text=full_text,
            detected_language=detected_lang,
            provider=self.name,
            status="ok",
            pronunciation=self._aggregate_pronunciation(scores_snapshot) if coach_mode else None,
        )

    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        """Transcribe WAV bytes via Azure Speech using closed PushAudioInputStream + continuous STT."""
        pcm, sample_rate, channels = wav_to_pcm(wav_bytes)
        if not pcm:
            return RecognitionResult(status="silence", provider=self.name)
        if sample_rate != 16000 or channels != 1:
            pcm = resample_pcm_16k_mono(pcm, sample_rate=sample_rate, channels=channels)

        async with self._semaphore:
            enable_prosody = coach_mode
            last_error: Exception | None = None
            for attempt in range(3):
                auth_token, sub_key = await self._resolver.get_auth_material(
                    force_refresh=(attempt > 0 and last_error is not None and _is_auth_error(str(last_error)))
                )
                try:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(
                            self._recognize_once_continuous_sync,
                            pcm,
                            language=language,
                            coach_mode=coach_mode,
                            enable_prosody=enable_prosody,
                            auth_token=auth_token,
                            subscription_key=sub_key,
                        ),
                        timeout=self._stt_timeout_sec,
                    )
                    self._ready = True
                    return result
                except asyncio.TimeoutError:
                    logger.warning("Azure STT timed out after %.1fs", self._stt_timeout_sec)
                    return RecognitionResult(
                        status="error",
                        provider=self.name,
                        error="Azure STT timed out",
                    )
                except AzureSpeechQuotaError as exc:
                    last_error = exc
                    if attempt == 0:
                        logger.warning("Azure Speech STT 429/quota hit; backing off briefly before retry")
                        await asyncio.sleep(0.6)
                        continue
                    raise
                except AzureSpeechError as exc:
                    last_error = exc
                    msg = str(exc)
                    if coach_mode and enable_prosody and _is_prosody_unsupported_error(msg):
                        logger.warning("Prosody assessment rejected by region/SKU; retrying without prosody")
                        enable_prosody = False
                        continue
                    if attempt == 0 and _is_auth_error(msg):
                        logger.warning("Azure Speech STT auth error; refreshing STS token once")
                        self._resolver.invalidate_token()
                        continue
                    raise

            assert last_error is not None
            raise last_error
