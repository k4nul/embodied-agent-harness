"""Deterministic serialization and time helpers."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Normalize an aware datetime to UTC, rejecting ambiguous naive values."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


def canonicalize(value: object) -> object:
    """Convert supported domain values to a canonical JSON-compatible tree."""

    if isinstance(value, datetime):
        return ensure_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, (UUID, Path)):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): canonicalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonicalize(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return canonicalize(model_dump(mode="python"))
    raise TypeError(f"value of type {type(value).__name__} is not JSON serializable")


def canonical_json(value: object) -> str:
    """Serialize a value with stable key ordering and no insignificant whitespace."""

    return json.dumps(
        canonicalize(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def sha256_digest(value: object) -> str:
    """Hash the canonical JSON representation of a value."""

    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def arguments_digest(arguments: dict[str, Any]) -> str:
    """Return the stable digest used to bind policy and confirmation decisions."""

    return sha256_digest(arguments)
