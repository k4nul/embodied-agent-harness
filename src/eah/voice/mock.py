"""Dependency-injected transcription for network-free tests."""

from __future__ import annotations

from eah.voice.models import (
    AudioInput,
    TranscriptionResult,
    VoiceInputError,
    validate_audio_input,
)


class MockTranscriptionProvider:
    """Return the transcript injected at composition time, never from headers."""

    def __init__(
        self,
        transcript: str,
        *,
        max_bytes: int = 10 * 1024 * 1024,
        max_duration_seconds: float = 15.0,
    ) -> None:
        text = transcript.strip()
        if not text:
            raise ValueError("mock transcript must not be blank")
        if max_bytes <= 0:
            raise ValueError("audio byte limit must be positive")
        if max_duration_seconds <= 0:
            raise ValueError("audio duration limit must be positive")
        self._transcript = text
        self._max_bytes = max_bytes
        self._max_duration_seconds = max_duration_seconds

    @property
    def name(self) -> str:
        return "mock"

    async def transcribe(
        self,
        audio: AudioInput,
        locale: str | None,
    ) -> TranscriptionResult:
        validate_audio_input(
            audio,
            max_bytes=self._max_bytes,
            max_duration_seconds=self._max_duration_seconds,
        )
        if not self._transcript:
            raise VoiceInputError("EMPTY_TRANSCRIPT", "음성에서 텍스트를 찾지 못했습니다.")
        return TranscriptionResult(
            text=self._transcript,
            provider_name=self.name,
            model_name="mock-transcription-v1",
            language=_language_from_locale(locale),
        )


def _language_from_locale(locale: str | None) -> str | None:
    if locale is None:
        return None
    language = locale.replace("_", "-").split("-", maxsplit=1)[0].strip().lower()
    return language if language.isalpha() and 2 <= len(language) <= 3 else None
