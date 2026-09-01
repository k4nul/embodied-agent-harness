"""OpenAI file-transcription provider for bounded push-to-talk audio."""

from __future__ import annotations

import math

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    OpenAIError,
    RateLimitError,
)

from eah.voice.mock import _language_from_locale
from eah.voice.models import (
    AudioInput,
    TranscriptionProviderError,
    TranscriptionResult,
    VoiceInputError,
    base_mime_type,
    validate_audio_input,
)

_EXTENSION_BY_MIME = {
    "audio/webm": "webm",
    "audio/wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "mp4",
    "audio/ogg": "ogg",
}


class OpenAITranscriptionProvider:
    """Send audio bytes server-side without persisting raw audio."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        client: AsyncOpenAI | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 1,
        max_bytes: int = 10 * 1024 * 1024,
        max_duration_seconds: float = 15.0,
    ) -> None:
        if not model.strip():
            raise ValueError("transcription model must not be blank")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > 120:
            raise ValueError("transcription timeout must be in (0, 120] seconds")
        if max_retries < 0 or max_retries > 2:
            raise ValueError("transcription retries must be between zero and two")
        if max_bytes <= 0:
            raise ValueError("audio byte limit must be positive")
        if (
            not math.isfinite(max_duration_seconds)
            or max_duration_seconds <= 0
            or max_duration_seconds > 60
        ):
            raise ValueError("audio duration limit must be in (0, 60] seconds")
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._max_bytes = max_bytes
        self._max_duration_seconds = max_duration_seconds
        self._client = client or AsyncOpenAI(
            api_key=api_key,
            timeout=timeout_seconds,
            max_retries=max_retries,
        )

    @property
    def name(self) -> str:
        return "openai"

    @property
    def model_name(self) -> str:
        return self._model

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
        mime_type = base_mime_type(audio.mime_type)
        extension = _EXTENSION_BY_MIME[mime_type]
        language = _language_from_locale(locale)
        try:
            if language is None:
                response = await self._client.audio.transcriptions.create(
                    model=self._model,
                    file=(f"recording.{extension}", audio.content, mime_type),
                    response_format="json",
                    timeout=self._timeout_seconds,
                )
            else:
                response = await self._client.audio.transcriptions.create(
                    model=self._model,
                    file=(f"recording.{extension}", audio.content, mime_type),
                    language=language,
                    response_format="json",
                    timeout=self._timeout_seconds,
                )
        except APITimeoutError as exc:
            raise TranscriptionProviderError(
                "TRANSCRIPTION_TIMEOUT", "음성 인식 요청 시간이 초과되었습니다."
            ) from exc
        except APIConnectionError as exc:
            raise TranscriptionProviderError(
                "TRANSCRIPTION_UNAVAILABLE", "음성 인식 서비스에 연결할 수 없습니다."
            ) from exc
        except RateLimitError as exc:
            raise TranscriptionProviderError(
                "TRANSCRIPTION_RATE_LIMITED", "음성 인식 요청 한도에 도달했습니다."
            ) from exc
        except APIStatusError as exc:
            raise TranscriptionProviderError(
                "TRANSCRIPTION_API_ERROR",
                f"음성 인식 서비스가 HTTP {exc.status_code} 오류를 반환했습니다.",
            ) from exc
        except OpenAIError as exc:
            raise TranscriptionProviderError(
                "TRANSCRIPTION_PROVIDER_ERROR", "음성 인식 요청이 실패했습니다."
            ) from exc

        normalized = response.text.strip()
        if not normalized:
            raise VoiceInputError("EMPTY_TRANSCRIPT", "음성에서 텍스트를 찾지 못했습니다.")
        if len(normalized) > 10_000:
            raise VoiceInputError("TRANSCRIPT_TOO_LARGE", "음성 인식 결과가 너무 깁니다.")
        return TranscriptionResult(
            text=normalized,
            provider_name=self.name,
            model_name=self._model,
            language=language,
        )
