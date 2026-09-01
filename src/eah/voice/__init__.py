"""Push-to-talk transcription and local safety phrase matching."""

from eah.voice.mock import MockTranscriptionProvider
from eah.voice.models import (
    SUPPORTED_AUDIO_MIME_TYPES,
    AudioInput,
    TranscriptionProviderError,
    TranscriptionResult,
    VoiceInputError,
    base_mime_type,
    validate_audio_input,
)
from eah.voice.openai import OpenAITranscriptionProvider
from eah.voice.provider import TranscriptionProvider
from eah.voice.stop_matcher import (
    FastPathIntent,
    FastPathMatch,
    match_fast_path,
    match_stop_phrase,
    normalize_utterance,
)

__all__ = [
    "SUPPORTED_AUDIO_MIME_TYPES",
    "AudioInput",
    "FastPathIntent",
    "FastPathMatch",
    "MockTranscriptionProvider",
    "OpenAITranscriptionProvider",
    "TranscriptionProvider",
    "TranscriptionProviderError",
    "TranscriptionResult",
    "VoiceInputError",
    "base_mime_type",
    "match_fast_path",
    "match_stop_phrase",
    "normalize_utterance",
    "validate_audio_input",
]
