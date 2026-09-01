"""Anchored local stop and emergency-stop phrase matching."""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class FastPathIntent(StrEnum):
    NONE = "NONE"
    STOP = "STOP"
    EMERGENCY_STOP = "EMERGENCY_STOP"


class FastPathMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    intent: FastPathIntent
    normalized_text: str


_KOREAN_COMMAND_SUFFIX = r"(?:해(?:\s*줘|\s*주세요)?|하세요|시켜(?:\s*줘)?|실행해)?"
_EMERGENCY_PATTERNS = (
    re.compile(rf"^(?:지금\s+)?(?:비상\s*정지|긴급\s*정지)\s*{_KOREAN_COMMAND_SUFFIX}$"),
    re.compile(r"^(?:please\s+)?(?:emergency\s+stop|e\s+stop|estop)(?:\s+now)?$"),
)
_STOP_PATTERNS = (
    re.compile(r"^(?:지금\s+)?멈춰(?:줘|주세요)?$"),
    re.compile(rf"^(?:지금\s+)?(?:정지|중지)\s*{_KOREAN_COMMAND_SUFFIX}$"),
    re.compile(r"^(?:지금\s+)?스톱(?:해|해줘)?$"),
    re.compile(r"^(?:please\s+)?(?:stop|halt|cancel\s+motion)(?:\s+now)?$"),
)


def normalize_utterance(text: str) -> str:
    """Normalize Unicode, case, and spacing without changing numeric semantics."""

    normalized = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", normalized).strip()


def _normalize_for_stop_matching(text: str) -> str:
    normalized = normalize_utterance(text)
    characters = [
        " " if unicodedata.category(character)[0] in {"P", "S"} else character
        for character in normalized
    ]
    return re.sub(r"\s+", " ", "".join(characters)).strip()


def match_fast_path(text: str) -> FastPathMatch:
    """Classify only complete, limited command forms; questions remain non-actions."""

    normalized = _normalize_for_stop_matching(text)
    if normalized and any(pattern.fullmatch(normalized) for pattern in _EMERGENCY_PATTERNS):
        return FastPathMatch(
            intent=FastPathIntent.EMERGENCY_STOP,
            normalized_text=normalized,
        )
    if normalized and any(pattern.fullmatch(normalized) for pattern in _STOP_PATTERNS):
        return FastPathMatch(intent=FastPathIntent.STOP, normalized_text=normalized)
    return FastPathMatch(intent=FastPathIntent.NONE, normalized_text=normalized)


def match_stop_phrase(text: str) -> FastPathIntent:
    """Convenience API for command services that only need the classification."""

    return match_fast_path(text).intent
