"""Conservative command-shape checks applied before remote planning."""

from __future__ import annotations

import re
import unicodedata

_ACTION_MARKERS = (
    r"상태(?:를)?\s*알려",
    r"거리(?:를)?\s*알려",
    r"led(?:를)?\s*(?:켜|꺼)",
    r"서보",
    r"진단\s*프로그램",
)
_COMPOUND_CONNECTOR = re.compile(
    r"(?:그리고|그런\s*다음|동시에|하고\s+나서|\bthen\b|\band\b)",
    flags=re.IGNORECASE,
)


def normalize_planner_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).strip()
    normalized = re.sub(r"[.!?。]+$", "", normalized).strip()
    return re.sub(r"\s+", " ", normalized)


def is_compound_command(text: str) -> bool:
    """Detect multiple known high-level requests without parsing free-form code."""

    normalized = normalize_planner_text(text)
    action_count = sum(
        bool(re.search(pattern, normalized, flags=re.IGNORECASE)) for pattern in _ACTION_MARKERS
    )
    return action_count > 1 or (
        action_count > 0 and _COMPOUND_CONNECTOR.search(normalized) is not None
    )
