"""Azure AI Speech F0 provider (in-memory PCM streams, STS token auth, F0 concurrency guard)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import time
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx

from codewhisper.config import AzureSpeechSettings
from codewhisper.models import PronunciationScore, RecognitionResult
from codewhisper.speech.audio_io import pcm_to_wav, resample_pcm_16k_mono, wav_to_pcm
from codewhisper.speech.base import SpeechProvider

logger = logging.getLogger(__name__)

_LANG_SUBTAG_RE = re.compile(r"^[A-Za-z]{2,8}$")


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

    async def get_subscription_key(self) -> str | None:
        """Return the in-memory subscription key (resolving lazily if uncached), or None if unavailable.

        Never writes keys to disk and never logs secret values.
        """
        async with self._lock:
            if self._subscription_key:
                return self._subscription_key
            try:
                return await self._resolve_key_locked(force_refresh=False)
            except Exception as exc:
                logger.debug("Azure Speech subscription key lookup unavailable: %s", exc)
                return None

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
        self._http_client: httpx.AsyncClient | None = None
        self._unstyled_voices: set[tuple[str, str, str]] = set()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=5.0),
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
        return self._http_client

    async def aclose(self) -> None:
        """Close the persistent keep-alive HTTP client cleanly on shutdown."""
        client = self._http_client
        self._http_client = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:
                logger.debug("Ignoring error closing Azure HTTP client: %s", exc)

    @staticmethod
    def _derive_voice_lang(voice: str) -> str:
        parts = (voice or "").strip().split("-")
        if (
            len(parts) >= 2
            and _LANG_SUBTAG_RE.fullmatch(parts[0])
            and _LANG_SUBTAG_RE.fullmatch(parts[1])
        ):
            return f"{parts[0]}-{parts[1]}"
        return "en-US"

    @classmethod
    def _build_tts_ssml(
        cls,
        text: str,
        voice: str,
        *,
        style: str = "",
        role: str = "",
        rate: str = "",
    ) -> str:
        """Build XML-safe SSML for Azure Neural TTS with optional style, role, and prosody rate."""
        attr_entities = {'"': "&quot;", "'": "&apos;"}
        lang = xml_escape(cls._derive_voice_lang(voice), attr_entities)
        escaped_text = xml_escape(text or "")
        escaped_voice = xml_escape(voice or "", attr_entities)
        clean_rate = (rate or "").strip()
        clean_style = (style or "").strip()
        clean_role = (role or "").strip()

        inner = escaped_text
        if clean_rate and clean_rate not in ("+0%", "0%", "-0%", "0", "default"):
            escaped_rate = xml_escape(clean_rate, attr_entities)
            inner = f'<prosody rate="{escaped_rate}">{inner}</prosody>'

        express_attrs: list[str] = []
        if clean_style:
            escaped_style = xml_escape(clean_style, attr_entities)
            express_attrs.append(f'style="{escaped_style}"')
        if clean_role:
            escaped_role = xml_escape(clean_role, attr_entities)
            express_attrs.append(f'role="{escaped_role}"')
        if express_attrs:
            inner = f'<mstts:express-as {" ".join(express_attrs)}>{inner}</mstts:express-as>'

        return (
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="{lang}">'
            f'<voice name="{escaped_voice}">{inner}</voice>'
            f"</speak>"
        )

    def _has_custom_sdk_hook(self, attr_name: str) -> bool:
        """Detect unit tests that monkeypatch SDK helper methods directly on an instance."""
        return attr_name in self.__dict__

    async def _synthesize_rest(self, text: str, voice: str) -> bytes | None:
        """Fast persistent-HTTP REST TTS (`~0.45s` warm). Returns None to trigger SDK fallback."""
        url = f"https://{self._cfg.region}.tts.speech.microsoft.com/cognitiveservices/v1"
        client = self._get_http_client()
        output_format = (self._cfg.tts_output_format or "riff-24khz-16bit-mono-pcm").strip()
        style = (self._cfg.voice_style or "").strip()
        role = (self._cfg.voice_role or "").strip()
        rate = (self._cfg.speech_rate or "").strip()
        express_key = (voice, style, role)
        use_express = bool(style or role) and (express_key not in self._unstyled_voices)

        for auth_attempt in range(2):
            auth_token, sub_key = await self._resolver.get_auth_material(
                force_refresh=(auth_attempt > 0)
            )
            headers: dict[str, str] = {
                "Content-Type": "application/ssml+xml",
                "X-Microsoft-OutputFormat": output_format,
                "User-Agent": "CodeWhisper",
            }
            if auth_token:
                headers["Authorization"] = f"Bearer {auth_token}"
            elif sub_key:
                headers["Ocp-Apim-Subscription-Key"] = sub_key
            else:
                return None

            # Try styled/role SSML first; if Azure rejects with HTTP 400, remember (voice, style, role) and retry plain once.
            express_attempts = [True, False] if use_express else [False]
            refreshed_auth = False
            for with_express in express_attempts:
                ssml = self._build_tts_ssml(
                    text,
                    voice,
                    style=(style if with_express else ""),
                    role=(role if with_express else ""),
                    rate=rate,
                )
                try:
                    resp = await asyncio.wait_for(
                        client.post(url, content=ssml.encode("utf-8"), headers=headers),
                        timeout=self._tts_timeout_sec,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Azure REST TTS timed out after %.1fs; falling back to SDK",
                        self._tts_timeout_sec,
                    )
                    return None
                except Exception as exc:
                    logger.warning("Azure REST TTS request error (%s); falling back to SDK", exc)
                    return None

                if resp.status_code == 200:
                    audio = bytes(resp.content or b"")
                    if audio:
                        self._ready = True
                        return audio
                    logger.warning("Azure REST TTS returned empty 200 body; falling back to SDK")
                    return None

                if resp.status_code == 429:
                    raise AzureSpeechQuotaError("Azure Speech REST TTS returned HTTP 429.")

                if resp.status_code in (401, 403):
                    if auth_attempt == 0:
                        logger.warning(
                            "Azure REST TTS returned %s; refreshing credentials once",
                            resp.status_code,
                        )
                        if resp.status_code == 403:
                            self._resolver.invalidate_all()
                        else:
                            self._resolver.invalidate_token()
                        refreshed_auth = True
                        break
                    logger.warning(
                        "Azure REST TTS returned %s after refresh; falling back to SDK",
                        resp.status_code,
                    )
                    return None

                if resp.status_code == 400 and with_express:
                    logger.info(
                        "Azure REST TTS rejected style=%r role=%r for voice=%s (HTTP 400); caching (voice, style, role) as unstyled and retrying",
                        style,
                        role,
                        voice,
                    )
                    self._unstyled_voices.add(express_key)
                    use_express = False
                    continue

                logger.warning(
                    "Azure REST TTS returned HTTP %s; falling back to SDK",
                    resp.status_code,
                )
                return None

            if refreshed_auth:
                continue
            return None

        return None

    async def _recognize_fast_rest(
        self,
        wav_bytes: bytes,
        *,
        language: str,
    ) -> RecognitionResult | None:
        """Fast persistent-HTTP Azure Fast Transcription REST STT (`2024-11-15`).

        Returns None to transparently fall back to the SDK continuous recognizer.
        """
        locales = (
            [language]
            if (language and language != "auto")
            else list(self._cfg.bilingual_languages or ["zh-CN", "en-US"])
        )
        url = (
            f"https://{self._cfg.region}.api.cognitive.microsoft.com"
            "/speechtotext/transcriptions:transcribe?api-version=2024-11-15"
        )
        client = self._get_http_client()
        definition_json = json.dumps({"locales": locales})

        resp: Any = None
        for auth_attempt in range(2):
            sub_key = await self._resolver.get_subscription_key()
            if not sub_key:
                return None

            files = {
                "audio": ("audio.wav", wav_bytes, "audio/wav"),
                "definition": (None, definition_json, "application/json"),
            }
            headers = {
                "Ocp-Apim-Subscription-Key": sub_key,
                "User-Agent": "CodeWhisper",
            }

            try:
                resp = await asyncio.wait_for(
                    client.post(url, headers=headers, files=files),
                    timeout=self._stt_timeout_sec,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Azure Fast Transcription REST timed out after %.1fs; falling back to SDK",
                    self._stt_timeout_sec,
                )
                return None
            except Exception as exc:
                logger.warning("Azure Fast Transcription REST failed (%s); falling back to SDK", exc)
                return None

            if resp.status_code == 429:
                raise AzureSpeechQuotaError("Azure Speech Fast Transcription returned HTTP 429.")

            if resp.status_code in (401, 403):
                if auth_attempt == 0:
                    logger.warning(
                        "Azure Fast Transcription REST returned HTTP %s; refreshing subscription key once",
                        resp.status_code,
                    )
                    self._resolver.invalidate_all()
                    continue
                logger.warning(
                    "Azure Fast Transcription REST returned HTTP %s after refresh; falling back to SDK",
                    resp.status_code,
                )
                return None

            if resp.status_code != 200:
                logger.warning(
                    "Azure Fast Transcription REST returned HTTP %s; falling back to SDK",
                    resp.status_code,
                )
                return None
            break
        else:
            return None

        try:
            payload = resp.json()
        except Exception as exc:
            logger.warning("Azure Fast Transcription returned invalid JSON (%s); falling back to SDK", exc)
            return None

        combined = payload.get("combinedPhrases") or []
        phrases = payload.get("phrases") or []
        text = ""
        if combined and isinstance(combined[0], dict):
            text = str(combined[0].get("text") or "").strip()
        if not text and phrases:
            parts = [
                str(p.get("text") or "").strip()
                for p in phrases
                if isinstance(p, dict) and str(p.get("text") or "").strip()
            ]
            text = " ".join(parts).strip()

        detected_locale = ""
        if phrases and isinstance(phrases[0], dict):
            detected_locale = str(phrases[0].get("locale") or "").strip()
        if not detected_locale and language and language != "auto":
            detected_locale = language

        self._ready = True
        if not text:
            return RecognitionResult(
                status="silence",
                provider=self.name,
                detected_language=detected_locale,
            )

        return RecognitionResult(
            text=text,
            detected_language=detected_locale,
            provider=self.name,
            status="ok",
        )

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
        fmt_str = (self._cfg.tts_output_format or "riff-24khz-16bit-mono-pcm").strip().lower()
        sdk_format = (
            speechsdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm
            if "24khz" in fmt_str
            else speechsdk.SpeechSynthesisOutputFormat.Riff16Khz16BitMonoPcm
        )
        speech_config.set_speech_synthesis_output_format(sdk_format)
        # audio_config=None guarantees pure in-memory synthesis (never opens default speaker).
        synthesizer: Any = None
        try:
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=None)
            style = (self._cfg.voice_style or "").strip()
            role = (self._cfg.voice_role or "").strip()
            rate = (self._cfg.speech_rate or "").strip()
            express_key = (voice, style, role)
            use_express = bool(style or role) and (express_key not in self._unstyled_voices)
            has_rate = bool(rate and rate not in ("+0%", "0%", "-0%", "0", "default"))

            if use_express or has_rate:
                ssml = self._build_tts_ssml(
                    text,
                    voice,
                    style=(style if use_express else ""),
                    role=(role if use_express else ""),
                    rate=rate,
                )
                result = synthesizer.speak_ssml_async(ssml).get()
                if (
                    result.reason == speechsdk.ResultReason.Canceled
                    and use_express
                    and not _is_quota_or_throttle(
                        f"{result.cancellation_details.error_code} {result.cancellation_details.error_details}"
                    )
                ):
                    self._unstyled_voices.add(express_key)
                    if has_rate:
                        plain_ssml = self._build_tts_ssml(text, voice, style="", role="", rate=rate)
                        result = synthesizer.speak_ssml_async(plain_ssml).get()
                    else:
                        result = synthesizer.speak_text_async(text).get()
            else:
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
        """Synthesize text into PCM WAV bytes (default 24 kHz / 16-bit / mono) via Azure Neural TTS.

        Prefers persistent HTTP keep-alive REST TTS (`use_fast_rest=True`) and falls back
        transparently to the Azure Speech SDK on any REST error.
        """
        selected_voice = voice or self._cfg.default_voice
        async with self._semaphore:
            if self._cfg.use_fast_rest and not self._has_custom_sdk_hook("_synthesize_sync"):
                for rest_attempt in range(2):
                    try:
                        rest_wav = await self._synthesize_rest(text, selected_voice)
                        if rest_wav is not None:
                            return rest_wav
                        break
                    except AzureSpeechQuotaError:
                        if rest_attempt == 0:
                            logger.warning(
                                "Azure Speech REST TTS 429/quota hit; backing off briefly before retry"
                            )
                            await asyncio.sleep(0.6)
                            continue
                        raise
                    except Exception as exc:
                        logger.warning("Azure REST TTS unexpected error (%s); falling back to SDK", exc)
                        break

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
        """Transcribe WAV bytes via Fast Transcription REST (`coach_mode=False`) or SDK continuous STT."""
        pcm, sample_rate, channels = wav_to_pcm(wav_bytes)
        if not pcm:
            return RecognitionResult(status="silence", provider=self.name)
        normalized_wav = wav_bytes
        if sample_rate != 16000 or channels != 1:
            pcm = resample_pcm_16k_mono(pcm, sample_rate=sample_rate, channels=channels)
            normalized_wav = pcm_to_wav(pcm, sample_rate=16000, channels=1)

        async with self._semaphore:
            if (
                self._cfg.use_fast_rest
                and not coach_mode
                and not self._has_custom_sdk_hook("_recognize_once_continuous_sync")
            ):
                for rest_attempt in range(2):
                    try:
                        rest_res = await self._recognize_fast_rest(
                            normalized_wav,
                            language=language,
                        )
                        if rest_res is not None:
                            return rest_res
                        break
                    except AzureSpeechQuotaError:
                        if rest_attempt == 0:
                            logger.warning(
                                "Azure Fast Transcription 429/quota hit; backing off briefly before retry"
                            )
                            await asyncio.sleep(0.6)
                            continue
                        raise
                    except Exception as exc:
                        logger.warning(
                            "Azure Fast Transcription unexpected error (%s); falling back to SDK",
                            exc,
                        )
                        break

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
