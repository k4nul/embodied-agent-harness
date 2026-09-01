"""Voice input and transcription boundary models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_AUDIO_MIME_TYPES = frozenset(
    {
        "audio/webm",
        "audio/wav",
        "audio/mpeg",
        "audio/mp4",
        "audio/ogg",
    }
)


class AudioInput(BaseModel):
    """One bounded push-to-talk recording held only for the request lifetime."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    content: bytes = Field(repr=False)
    mime_type: str
    duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class TranscriptionResult(BaseModel):
    """Normalized text returned by a transcription provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=10_000)
    provider_name: str
    model_name: str
    language: str | None = None


class VoiceInputError(ValueError):
    """A client audio boundary failed before a provider call."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail


class TranscriptionProviderError(RuntimeError):
    """The configured provider failed without yielding a transcript."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail


def validate_audio_input(
    audio: AudioInput,
    *,
    max_bytes: int,
    max_duration_seconds: float,
) -> None:
    """Enforce MIME, size, declared duration, and non-empty input limits."""

    if not audio.content:
        raise VoiceInputError("EMPTY_AUDIO", "오디오 데이터가 비어 있습니다.")
    if base_mime_type(audio.mime_type) not in SUPPORTED_AUDIO_MIME_TYPES:
        raise VoiceInputError("UNSUPPORTED_AUDIO_MIME", "지원하지 않는 오디오 형식입니다.")
    if len(audio.content) > max_bytes:
        raise VoiceInputError("AUDIO_TOO_LARGE", "오디오 크기 제한을 초과했습니다.")
    if audio.duration_seconds is not None and audio.duration_seconds > max_duration_seconds:
        raise VoiceInputError("AUDIO_TOO_LONG", "오디오 녹음 시간 제한을 초과했습니다.")


def base_mime_type(value: str) -> str:
    """Return the normalized media type while ignoring safe MIME parameters."""

    return value.split(";", maxsplit=1)[0].strip().casefold()
