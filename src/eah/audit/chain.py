"""Append-only, tamper-evident SHA-256 audit chain."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select

from eah.domain import ActorType, canonical_json, canonicalize, ensure_utc, sha256_digest, utc_now
from eah.persistence import AuditEventRow, Database

from .models import AuditEvent, AuditVerificationResult

GENESIS_HASH = "0" * 64
_AUDIT_LOCKS: dict[str, asyncio.Lock] = {}


def audit_hash_payload(
    *,
    sequence: int,
    event_id: UUID | str,
    event_type: str,
    request_id: UUID | str | None,
    action_id: UUID | str | None,
    device_id: str | None,
    actor_type: ActorType | str,
    payload: dict[str, Any],
    created_at: datetime,
    previous_hash: str,
) -> dict[str, object]:
    return {
        "sequence": sequence,
        "event_type": event_type,
        "identifiers": {
            "event_id": str(event_id),
            "request_id": str(request_id) if request_id is not None else None,
            "action_id": str(action_id) if action_id is not None else None,
            "device_id": device_id,
            "actor_type": (actor_type.value if isinstance(actor_type, ActorType) else actor_type),
        },
        "payload": payload,
        "created_at": ensure_utc(created_at),
        "previous_hash": previous_hash,
    }


def compute_event_hash(
    *,
    sequence: int,
    event_id: UUID | str,
    event_type: str,
    request_id: UUID | str | None,
    action_id: UUID | str | None,
    device_id: str | None,
    actor_type: ActorType | str,
    payload: dict[str, Any],
    created_at: datetime,
    previous_hash: str,
) -> str:
    return sha256_digest(
        audit_hash_payload(
            sequence=sequence,
            event_id=event_id,
            event_type=event_type,
            request_id=request_id,
            action_id=action_id,
            device_id=device_id,
            actor_type=actor_type,
            payload=payload,
            created_at=created_at,
            previous_hash=previous_hash,
        )
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _row_to_event(row: AuditEventRow) -> AuditEvent:
    return AuditEvent(
        event_id=UUID(row.event_id),
        sequence=row.sequence,
        event_type=row.event_type,
        request_id=UUID(row.request_id) if row.request_id is not None else None,
        action_id=UUID(row.action_id) if row.action_id is not None else None,
        device_id=row.device_id,
        actor_type=ActorType(row.actor_type),
        payload=row.payload,
        created_at=_as_utc(row.created_at),
        previous_hash=row.previous_hash,
        event_hash=row.event_hash,
    )


class AuditLog:
    """Serialize appends and verify every stored chain link."""

    def __init__(self, database: Database) -> None:
        self._database = database
        # Multiple AuditLog facades over the same process/database still share the
        # sequence allocation critical section.
        self._append_lock = _AUDIT_LOCKS.setdefault(database.url, asyncio.Lock())

    async def append(
        self,
        event_type: str,
        *,
        actor_type: ActorType,
        payload: dict[str, Any] | None = None,
        request_id: UUID | None = None,
        action_id: UUID | None = None,
        device_id: str | None = None,
        created_at: datetime | None = None,
    ) -> AuditEvent:
        timestamp = ensure_utc(created_at) if created_at is not None else utc_now()
        canonical_payload_value = canonicalize(payload if payload is not None else {})
        if not isinstance(canonical_payload_value, dict):
            raise TypeError("audit payload must be a JSON object")
        canonical_payload = cast(dict[str, Any], canonical_payload_value)
        async with self._append_lock:
            async with self._database.session() as session:
                result = await session.execute(
                    select(AuditEventRow).order_by(AuditEventRow.sequence.desc()).limit(1)
                )
                previous = result.scalar_one_or_none()
                sequence = 1 if previous is None else previous.sequence + 1
                previous_hash = GENESIS_HASH if previous is None else previous.event_hash
                event_id = uuid4()
                event_hash = compute_event_hash(
                    sequence=sequence,
                    event_id=event_id,
                    event_type=event_type,
                    request_id=request_id,
                    action_id=action_id,
                    device_id=device_id,
                    actor_type=actor_type,
                    payload=canonical_payload,
                    created_at=timestamp,
                    previous_hash=previous_hash,
                )
                row = AuditEventRow(
                    event_id=str(event_id),
                    sequence=sequence,
                    event_type=event_type,
                    request_id=str(request_id) if request_id is not None else None,
                    action_id=str(action_id) if action_id is not None else None,
                    device_id=device_id,
                    actor_type=actor_type.value,
                    payload=canonical_payload,
                    created_at=timestamp,
                    previous_hash=previous_hash,
                    event_hash=event_hash,
                )
                session.add(row)
                await session.flush()
                return _row_to_event(row)

    async def list_events(
        self, *, action_id: UUID | None = None, limit: int | None = None
    ) -> list[AuditEvent]:
        if limit is not None and limit <= 0:
            raise ValueError("audit event limit must be positive")
        async with self._database.session() as session:
            statement = select(AuditEventRow).order_by(AuditEventRow.sequence)
            if action_id is not None:
                statement = statement.where(AuditEventRow.action_id == str(action_id))
            if limit is not None:
                statement = statement.limit(limit)
            result = await session.execute(statement)
            return [_row_to_event(row) for row in result.scalars()]

    async def verify(self) -> AuditVerificationResult:
        async with self._database.session() as session:
            result = await session.execute(select(AuditEventRow).order_by(AuditEventRow.sequence))
            rows = list(result.scalars())
        expected_previous_hash = GENESIS_HASH
        for expected_sequence, row in enumerate(rows, start=1):
            if row.sequence != expected_sequence:
                return AuditVerificationResult(
                    valid=False,
                    event_count=len(rows),
                    mismatch_sequence=row.sequence,
                    reason=(
                        f"non-contiguous sequence: expected {expected_sequence}, "
                        f"found {row.sequence}"
                    ),
                )
            if row.previous_hash != expected_previous_hash:
                return AuditVerificationResult(
                    valid=False,
                    event_count=len(rows),
                    mismatch_sequence=row.sequence,
                    reason="previous hash does not match prior event",
                )
            expected_hash = compute_event_hash(
                sequence=row.sequence,
                event_id=row.event_id,
                event_type=row.event_type,
                request_id=row.request_id,
                action_id=row.action_id,
                device_id=row.device_id,
                actor_type=row.actor_type,
                payload=row.payload,
                created_at=_as_utc(row.created_at),
                previous_hash=row.previous_hash,
            )
            if row.event_hash != expected_hash:
                return AuditVerificationResult(
                    valid=False,
                    event_count=len(rows),
                    mismatch_sequence=row.sequence,
                    reason="event hash mismatch",
                )
            expected_previous_hash = row.event_hash
        return AuditVerificationResult(valid=True, event_count=len(rows))

    async def export_jsonl(self, *, action_id: UUID | None = None) -> str:
        events = await self.list_events(action_id=action_id)
        if not events:
            return ""
        return "".join(canonical_json(event.model_dump(mode="python")) + "\n" for event in events)
