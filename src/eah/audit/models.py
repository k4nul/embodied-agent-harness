"""Typed audit event and verification result models."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from eah.domain import ActorType, ensure_utc


class AuditModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuditEvent(AuditModel):
    event_id: UUID
    sequence: int = Field(gt=0)
    event_type: str = Field(min_length=1, max_length=128)
    request_id: UUID | None = None
    action_id: UUID | None = None
    device_id: str | None = None
    actor_type: ActorType
    payload: dict[str, Any]
    created_at: datetime
    previous_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    event_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class AuditVerificationResult(AuditModel):
    valid: bool
    event_count: int = Field(ge=0)
    mismatch_sequence: int | None = None
    reason: str | None = None
