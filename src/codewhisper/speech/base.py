"""Abstract base interface for CodeWhisper V2 speech providers."""

from __future__ import annotations

from abc import ABC, abstractmethod

from codewhisper.models import RecognitionResult


class SpeechProvider(ABC):
    """Pluggable speech synthesis & recognition backend."""

    name: str = "base"

    @abstractmethod
    async def synthesize_wav(self, text: str, voice: str | None = None) -> bytes:
        """Synthesize `text` into 16 kHz / 16-bit / mono PCM WAV bytes."""

    @abstractmethod
    async def recognize_wav(
        self,
        wav_bytes: bytes,
        *,
        language: str = "auto",
        coach_mode: bool = False,
    ) -> RecognitionResult:
        """Transcribe WAV audio bytes (16 kHz 16-bit mono PCM) with optional pronunciation assessment."""

    async def warm_up(self) -> None:
        """Optional async startup warm-up (e.g. fetch keys/STS token)."""

    def is_ready(self) -> bool:
        return True
