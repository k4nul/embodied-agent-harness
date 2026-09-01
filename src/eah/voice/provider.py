"""Transcription provider contract."""

from __future__ import annotations

from typing import Protocol

from eah.voice.models import AudioInput, TranscriptionResult


class TranscriptionProvider(Protocol):
    @property
    def name(self) -> str:
        """Stable provider identifier."""
        ...

    async def transcribe(
        self,
        audio: AudioInput,
        locale: str | None,
    ) -> TranscriptionResult:
        """Transcribe one validated, bounded recording."""
        ...
