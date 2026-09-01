"""One-time confirmation tokens bound to an exact action and policy decision."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update

from eah.domain import ensure_utc, sha256_digest, utc_now
from eah.persistence import ConfirmationRow, Database

_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class ConfirmationErrorCode(StrEnum):
    INVALID = "CONFIRMATION_INVALID"
    EXPIRED = "CONFIRMATION_EXPIRED"
    REPLAYED = "CONFIRMATION_REPLAYED"
    BINDING_MISMATCH = "CONFIRMATION_BINDING_MISMATCH"
    POLICY_VERSION_CHANGED = "CONFIRMATION_POLICY_VERSION_CHANGED"
    REVALIDATION_REQUIRED = "CONFIRMATION_REVALIDATION_REQUIRED"


class ConfirmationError(ValueError):
    def __init__(self, code: ConfirmationErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


class ConfirmationChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID
    token: str = Field(min_length=32)
    expires_at: datetime
    action_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary: str

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ConfirmationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID
    action_id: UUID
    consumed_at: datetime
    state_changed_since_issue: bool
    revalidated_state_revision: int


def _database_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ConfirmationManager:
    """Issue and atomically consume hashed, one-time confirmation tokens."""

    def __init__(
        self,
        database: Database,
        *,
        ttl_seconds: int = 60,
        hash_pepper: bytes = b"",
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("confirmation TTL must be positive")
        self._database = database
        self._ttl = timedelta(seconds=ttl_seconds)
        self._pepper = hash_pepper
        self._consume_lock = asyncio.Lock()

    def token_hash(self, token: str) -> str:
        """Return the stored form; exposed for verification without exposing raw tokens."""

        return hashlib.sha256(self._pepper + token.encode("utf-8")).hexdigest()

    async def issue(
        self,
        *,
        action_id: UUID,
        device_id: str,
        capability_id: str,
        arguments_digest: str,
        policy_version: str,
        state_revision: int,
        summary: str,
        now: datetime | None = None,
    ) -> ConfirmationChallenge:
        if _DIGEST_PATTERN.fullmatch(arguments_digest) is None:
            raise ValueError("arguments_digest must be a lowercase SHA-256 digest")
        if state_revision < 0:
            raise ValueError("state revision cannot be negative")
        if not device_id or not capability_id or not policy_version:
            raise ValueError("confirmation binding fields cannot be empty")
        issued_at = ensure_utc(now) if now is not None else utc_now()
        expires_at = issued_at + self._ttl
        token = secrets.token_urlsafe(32)
        confirmation_id = uuid4()
        action_digest = sha256_digest(
            {
                "action_id": action_id,
                "device_id": device_id,
                "capability_id": capability_id,
                "arguments_digest": arguments_digest,
                "policy_version": policy_version,
            }
        )
        row = ConfirmationRow(
            confirmation_id=str(confirmation_id),
            token_hash=self.token_hash(token),
            action_id=str(action_id),
            device_id=device_id,
            capability_id=capability_id,
            arguments_digest=arguments_digest,
            policy_version=policy_version,
            state_revision=state_revision,
            expires_at=expires_at,
            created_at=issued_at,
        )
        async with self._database.session() as session:
            session.add(row)
        return ConfirmationChallenge(
            confirmation_id=confirmation_id,
            token=token,
            expires_at=expires_at,
            action_digest=action_digest,
            summary=summary,
        )

    async def consume(
        self,
        token: str,
        *,
        action_id: UUID,
        device_id: str,
        capability_id: str,
        arguments_digest: str,
        policy_version: str,
        revalidated_state_revision: int,
        policy_revalidated: bool,
        now: datetime | None = None,
    ) -> ConfirmationReceipt:
        if _TOKEN_PATTERN.fullmatch(token) is None:
            raise ConfirmationError(ConfirmationErrorCode.INVALID, "confirmation token is invalid")
        consumed_at = ensure_utc(now) if now is not None else utc_now()
        token_hash = self.token_hash(token)
        async with self._consume_lock:
            async with self._database.session() as session:
                result = await session.execute(
                    select(ConfirmationRow).where(ConfirmationRow.token_hash == token_hash)
                )
                row = result.scalar_one_or_none()
                if row is None:
                    raise ConfirmationError(
                        ConfirmationErrorCode.INVALID, "confirmation token is invalid"
                    )
                if row.used_at is not None:
                    raise ConfirmationError(
                        ConfirmationErrorCode.REPLAYED,
                        "confirmation token has already been used",
                    )
                if consumed_at >= _database_datetime(row.expires_at):
                    raise ConfirmationError(
                        ConfirmationErrorCode.EXPIRED, "confirmation token has expired"
                    )
                expected_bindings = (
                    str(action_id),
                    device_id,
                    capability_id,
                    arguments_digest,
                )
                actual_bindings = (
                    row.action_id,
                    row.device_id,
                    row.capability_id,
                    row.arguments_digest,
                )
                if not secrets.compare_digest(
                    "\x00".join(expected_bindings), "\x00".join(actual_bindings)
                ):
                    raise ConfirmationError(
                        ConfirmationErrorCode.BINDING_MISMATCH,
                        "confirmation token does not match this action",
                    )
                if not secrets.compare_digest(row.policy_version, policy_version):
                    raise ConfirmationError(
                        ConfirmationErrorCode.POLICY_VERSION_CHANGED,
                        "policy version changed; a new confirmation is required",
                    )
                state_changed = row.state_revision != revalidated_state_revision
                if not policy_revalidated:
                    raise ConfirmationError(
                        ConfirmationErrorCode.REVALIDATION_REQUIRED,
                        "policy must be re-evaluated immediately before confirmation",
                    )
                update_result = await session.execute(
                    update(ConfirmationRow)
                    .where(
                        ConfirmationRow.confirmation_id == row.confirmation_id,
                        ConfirmationRow.used_at.is_(None),
                    )
                    .values(used_at=consumed_at)
                    .returning(ConfirmationRow.confirmation_id)
                )
                if update_result.scalar_one_or_none() is None:
                    raise ConfirmationError(
                        ConfirmationErrorCode.REPLAYED,
                        "confirmation token has already been used",
                    )
                return ConfirmationReceipt(
                    confirmation_id=UUID(row.confirmation_id),
                    action_id=action_id,
                    consumed_at=consumed_at,
                    state_changed_since_issue=state_changed,
                    revalidated_state_revision=revalidated_state_revision,
                )
