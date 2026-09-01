"""Versioned HTTP request and RFC 7807 response models."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextCommandRequest(APIModel):
    session_id: UUID | None = None
    device_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=10_000)
    locale: str = Field(default="ko-KR", min_length=2, max_length=35)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=255)


class ConfirmationRequest(APIModel):
    token: str = Field(min_length=32, max_length=512)


class ProblemDetails(APIModel):
    type: str
    title: str
    status: int
    detail: str
    error_code: str
    request_id: UUID
    action_id: UUID | None = None
    rule_ids: list[str] = Field(default_factory=list)
    errors: list[dict[str, Any]] | None = None
