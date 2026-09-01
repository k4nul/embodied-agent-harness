from __future__ import annotations

from typing import cast

import pytest
from openai import AsyncOpenAI, OpenAIError
from openai.types.audio import Transcription

from eah.voice import (
    AudioInput,
    MockTranscriptionProvider,
    OpenAITranscriptionProvider,
    TranscriptionProviderError,
    VoiceInputError,
)


class FakeTranscriptions:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[dict[str, object]] = []

    async def create(self, **kwargs: object) -> Transcription:
        self.calls.append(kwargs)
        return Transcription(text=self.text)


class FakeAudio:
    def __init__(self, transcriptions: FakeTranscriptions) -> None:
        self.transcriptions = transcriptions


class FakeClient:
    def __init__(self, transcriptions: FakeTranscriptions) -> None:
        self.audio = FakeAudio(transcriptions)


class RaisingTranscriptions:
    async def create(self, **kwargs: object) -> Transcription:
        del kwargs
        raise OpenAIError("failed")


def audio(
    content: bytes = b"fake-audio",
    mime_type: str = "audio/webm",
    duration_seconds: float | None = 1.0,
) -> AudioInput:
    return AudioInput(
        content=content,
        mime_type=mime_type,
        duration_seconds=duration_seconds,
    )


async def test_mock_transcript_is_dependency_injected() -> None:
    provider = MockTranscriptionProvider(" LED 켜줘 ")
    result = await provider.transcribe(audio(), "ko-KR")
    assert result.text == "LED 켜줘"
    assert result.language == "ko"
    assert result.provider_name == "mock"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model": ""},
        {"model": "test", "timeout_seconds": 0},
        {"model": "test", "max_retries": -1},
        {"model": "test", "max_bytes": 0},
        {"model": "test", "max_duration_seconds": float("inf")},
    ],
)
def test_openai_transcription_rejects_invalid_configuration(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        OpenAITranscriptionProvider(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("audio_input", "error_code"),
    [
        (audio(content=b""), "EMPTY_AUDIO"),
        (audio(mime_type="application/octet-stream"), "UNSUPPORTED_AUDIO_MIME"),
        (audio(content=b"x" * 21), "AUDIO_TOO_LARGE"),
        (audio(duration_seconds=16), "AUDIO_TOO_LONG"),
    ],
)
async def test_audio_boundaries_are_checked_before_transcription(
    audio_input: AudioInput,
    error_code: str,
) -> None:
    provider = MockTranscriptionProvider("상태 알려줘", max_bytes=20)
    with pytest.raises(VoiceInputError) as exc_info:
        await provider.transcribe(audio_input, "ko-KR")
    assert exc_info.value.error_code == error_code


async def test_openai_transcription_uses_server_derived_filename_and_timeout() -> None:
    fake = FakeTranscriptions(" 거리 알려줘 ")
    client = cast(AsyncOpenAI, FakeClient(fake))
    provider = OpenAITranscriptionProvider(
        model="configured-transcription-model",
        client=client,
        timeout_seconds=7,
    )
    result = await provider.transcribe(audio(), "ko-KR")
    assert result.text == "거리 알려줘"
    request = fake.calls[0]
    assert request["model"] == "configured-transcription-model"
    assert request["language"] == "ko"
    assert request["timeout"] == 7
    filename, content, mime_type = cast(tuple[str, bytes, str], request["file"])
    assert filename == "recording.webm"
    assert content == b"fake-audio"
    assert mime_type == "audio/webm"


async def test_openai_accepts_allowlisted_mime_parameters_but_strips_them() -> None:
    fake = FakeTranscriptions("상태 알려줘")
    client = cast(AsyncOpenAI, FakeClient(fake))
    provider = OpenAITranscriptionProvider(model="test", client=client)
    await provider.transcribe(audio(mime_type="audio/webm; codecs=opus"), "ko-KR")
    _, _, mime_type = cast(tuple[str, bytes, str], fake.calls[0]["file"])
    assert mime_type == "audio/webm"


async def test_openai_empty_transcript_is_rejected() -> None:
    fake = FakeTranscriptions("   ")
    client = cast(AsyncOpenAI, FakeClient(fake))
    provider = OpenAITranscriptionProvider(model="test", client=client)
    with pytest.raises(VoiceInputError) as exc_info:
        await provider.transcribe(audio(), None)
    assert exc_info.value.error_code == "EMPTY_TRANSCRIPT"


async def test_openai_does_not_call_provider_for_invalid_mime() -> None:
    fake = FakeTranscriptions("ignored")
    client = cast(AsyncOpenAI, FakeClient(fake))
    provider = OpenAITranscriptionProvider(model="test", client=client)
    with pytest.raises(VoiceInputError):
        await provider.transcribe(audio(mime_type="text/plain"), "ko-KR")
    assert fake.calls == []


async def test_openai_transcription_provider_error_is_normalized() -> None:
    client = cast(AsyncOpenAI, FakeClient(cast(FakeTranscriptions, RaisingTranscriptions())))
    provider = OpenAITranscriptionProvider(model="test", client=client)
    with pytest.raises(TranscriptionProviderError) as exc_info:
        await provider.transcribe(audio(), "ko-KR")
    assert exc_info.value.error_code == "TRANSCRIPTION_PROVIDER_ERROR"


async def test_openai_transcript_length_is_bounded() -> None:
    fake = FakeTranscriptions("x" * 10_001)
    client = cast(AsyncOpenAI, FakeClient(fake))
    provider = OpenAITranscriptionProvider(model="test", client=client)
    with pytest.raises(VoiceInputError) as exc_info:
        await provider.transcribe(audio(), None)
    assert exc_info.value.error_code == "TRANSCRIPT_TOO_LARGE"
