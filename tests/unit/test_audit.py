from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import update

from eah.audit import GENESIS_HASH, AuditLog
from eah.domain import ActorType
from eah.persistence import AuditEventRow, Database, sqlite_url


async def make_audit_log(tmp_path: Path, filename: str = "audit.db") -> tuple[Database, AuditLog]:
    database = Database(sqlite_url(tmp_path / filename))
    await database.initialize()
    return database, AuditLog(database)


@pytest.mark.asyncio
async def test_valid_hash_chain_and_export(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        action_id = uuid4()
        first = await audit.append(
            "action.received",
            actor_type=ActorType.USER,
            payload={"text": "LED 켜줘"},
            action_id=action_id,
            device_id="sim-01",
        )
        second = await audit.append(
            "action.succeeded",
            actor_type=ActorType.SYSTEM,
            payload={"result": {"led": True}},
            action_id=action_id,
            device_id="sim-01",
        )

        assert first.sequence == 1
        assert first.previous_hash == GENESIS_HASH
        assert second.previous_hash == first.event_hash
        verification = await audit.verify()
        assert verification.valid
        assert verification.event_count == 2

        exported = await audit.export_jsonl(action_id=action_id)
        lines = exported.splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["event_type"] == "action.received"
        assert "LED 켜줘" in exported
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_payload_tampering_is_detected(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        await audit.append(
            "policy.decision",
            actor_type=ActorType.POLICY,
            payload={"decision": "DENY"},
        )
        async with database.session() as session:
            await session.execute(
                update(AuditEventRow)
                .where(AuditEventRow.sequence == 1)
                .values(payload={"decision": "ALLOW"})
            )

        verification = await audit.verify()
        assert not verification.valid
        assert verification.mismatch_sequence == 1
        assert verification.reason == "event hash mismatch"
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_hash_tampering_is_detected(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        await audit.append("safety.stop", actor_type=ActorType.SAFETY, payload={"reason": "user"})
        await audit.append("execution.completed", actor_type=ActorType.SYSTEM, payload={"ok": True})
        async with database.session() as session:
            await session.execute(
                update(AuditEventRow).where(AuditEventRow.sequence == 1).values(event_hash="f" * 64)
            )

        verification = await audit.verify()
        assert not verification.valid
        assert verification.mismatch_sequence == 1
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_concurrent_appends_have_unique_contiguous_sequences(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        second_facade = AuditLog(database)
        events = await asyncio.gather(
            *(
                (audit if index % 2 else second_facade).append(
                    "action.progress",
                    actor_type=ActorType.ADAPTER,
                    payload={"index": index},
                )
                for index in range(25)
            )
        )

        assert sorted(event.sequence for event in events) == list(range(1, 26))
        assert (await audit.verify()).valid
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_invalid_actor_tampering_is_reported_not_raised(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        await audit.append("action.received", actor_type=ActorType.SYSTEM, payload={})
        async with database.session() as session:
            await session.execute(
                update(AuditEventRow).where(AuditEventRow.sequence == 1).values(actor_type="ROOT")
            )

        verification = await audit.verify()
        assert not verification.valid
        assert verification.mismatch_sequence == 1
        assert verification.reason == "event hash mismatch"
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_invalid_payload_and_list_limits_are_rejected(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        with pytest.raises(TypeError, match="JSON object"):
            await audit.append(
                "invalid.payload",
                actor_type=ActorType.SYSTEM,
                payload=cast(dict[str, Any], ["not", "an", "object"]),
            )
        await audit.append("one", actor_type=ActorType.SYSTEM, payload={})
        await audit.append("two", actor_type=ActorType.SYSTEM, payload={})
        assert len(await audit.list_events(limit=1)) == 1
        with pytest.raises(ValueError, match="positive"):
            await audit.list_events(limit=0)
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_sequence_gap_and_previous_hash_tampering_are_distinguished(
    tmp_path: Path,
) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        await audit.append("one", actor_type=ActorType.SYSTEM, payload={})
        async with database.session() as session:
            await session.execute(
                update(AuditEventRow).where(AuditEventRow.sequence == 1).values(sequence=2)
            )
        gap = await audit.verify()
        assert not gap.valid
        assert gap.reason is not None and "non-contiguous" in gap.reason
    finally:
        await database.dispose()

    second_database, second_audit = await make_audit_log(tmp_path, "second-audit.db")
    try:
        await second_audit.append("one", actor_type=ActorType.SYSTEM, payload={})
        await second_audit.append("two", actor_type=ActorType.SYSTEM, payload={})
        async with second_database.session() as session:
            await session.execute(
                update(AuditEventRow)
                .where(AuditEventRow.sequence == 2)
                .values(previous_hash="a" * 64)
            )
        link = await second_audit.verify()
        assert not link.valid
        assert link.reason == "previous hash does not match prior event"
    finally:
        await second_database.dispose()


@pytest.mark.asyncio
async def test_empty_chain_is_valid_and_exports_empty(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        verification = await audit.verify()
        assert verification.valid
        assert verification.event_count == 0
        assert await audit.export_jsonl() == ""
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_orm_mutation_is_rejected(tmp_path: Path) -> None:
    database, audit = await make_audit_log(tmp_path)
    try:
        event = await audit.append("action.received", actor_type=ActorType.SYSTEM, payload={})
        with pytest.raises(RuntimeError, match="append-only"):
            async with database.session() as session:
                row = await session.get(AuditEventRow, str(event.event_id))
                assert row is not None
                row.event_type = "tampered"
    finally:
        await database.dispose()
