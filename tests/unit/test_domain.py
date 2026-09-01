from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from eah.domain import (
    ActionRecord,
    ActionStatus,
    CommandEnvelope,
    CommandSource,
    ConfirmationPolicy,
    DeviceSnapshot,
    RiskLevel,
    arguments_digest,
    canonical_json,
    sha256_digest,
)
from eah.persistence import (
    ActionRepository,
    CommandRepository,
    Database,
    DuplicateIdempotencyKeyError,
    sqlite_url,
)


def test_command_envelope_is_typed_and_utc() -> None:
    command = CommandEnvelope(
        device_id="sim-01",
        source=CommandSource.TEXT,
        raw_text="LED 켜줘",
        normalized_text="led 켜줘",
        idempotency_key="client-1",
    )

    assert isinstance(command.request_id, UUID)
    assert command.received_at.tzinfo is UTC
    assert command.source is CommandSource.TEXT


def test_command_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        CommandEnvelope(
            device_id="sim-01",
            raw_text="상태",
            normalized_text="상태",
            idempotency_key="client-2",
            received_at=datetime(2026, 1, 1),
        )


def test_canonical_json_and_digest_are_order_independent() -> None:
    first = {"b": [2, 1], "a": {"value": True}}
    second = {"a": {"value": True}, "b": [2, 1]}

    assert canonical_json(first) == canonical_json(second)
    assert sha256_digest(first) == sha256_digest(second)
    assert len(sha256_digest(first)) == 64


def test_canonical_json_rejects_nan() -> None:
    with pytest.raises(ValueError):
        canonical_json({"value": float("nan")})

    with pytest.raises(ValidationError):
        DeviceSnapshot(
            device_id="sim-01",
            online=True,
            controller_ready=True,
            estop_latched=False,
            state_revision=1,
            distance_sensor={"distance_m": float("inf"), "healthy": True},
        )


def test_action_rejects_mismatched_arguments_digest() -> None:
    with pytest.raises(ValidationError, match="arguments_digest"):
        ActionRecord(
            request_id=uuid4(),
            session_id=uuid4(),
            device_id="sim-01",
            capability_id="device.set_led",
            tool_name="device_set_led",
            validated_arguments={"state": True},
            arguments_digest=arguments_digest({"state": False}),
            risk_level=RiskLevel.LOW_RISK,
            confirmation_policy=ConfirmationPolicy.NEVER,
            prompt_version="agent-v1",
            model_name="mock",
            provider_name="mock",
        )


@pytest.mark.asyncio
async def test_command_and_action_repositories_round_trip_aware_timestamps(
    tmp_path: Path,
) -> None:
    database = Database(sqlite_url(tmp_path / "repositories.db"))
    await database.initialize()
    try:
        async with database.session() as session:
            assert (await session.execute(text("PRAGMA journal_mode"))).scalar_one() == "wal"
            assert (await session.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
            assert (await session.execute(text("PRAGMA busy_timeout"))).scalar_one() == 5000
        assert await database.migration_revision() is None
        async with database.session() as session:
            await session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
            await session.execute(
                text("INSERT INTO alembic_version (version_num) VALUES ('0001_initial')")
            )
        assert await database.migration_revision() == "0001_initial"
        command = CommandEnvelope(
            device_id="sim-01",
            raw_text="LED 켜줘",
            normalized_text="led 켜줘",
            idempotency_key="repository-roundtrip",
        )
        commands = CommandRepository(database)
        await commands.add(command)
        stored_command = await commands.find_by_idempotency_key(command.idempotency_key)
        assert stored_command is not None
        assert stored_command.request_id == str(command.request_id)
        duplicate = command.model_copy(
            update={"request_id": uuid4(), "session_id": uuid4(), "raw_text": "LED 꺼줘"}
        )
        with pytest.raises(DuplicateIdempotencyKeyError):
            await commands.add(duplicate)

        arguments = {"state": True}
        action = ActionRecord(
            request_id=command.request_id,
            session_id=command.session_id,
            device_id=command.device_id,
            capability_id="device.set_led",
            tool_name="device_set_led",
            validated_arguments=arguments,
            arguments_digest=arguments_digest(arguments),
            risk_level=RiskLevel.LOW_RISK,
            confirmation_policy=ConfirmationPolicy.NEVER,
            prompt_version="agent-v1",
            model_name="mock",
            provider_name="mock",
        )
        actions = ActionRepository(database)
        await actions.add(action)

        stored = await actions.get(action.action_id)
        by_request = await actions.get_by_request_id(command.request_id)
        assert stored is not None
        assert by_request is not None
        assert stored.created_at.tzinfo is UTC
        assert by_request.action_id == action.action_id
        assert await actions.count_active_for_device("sim-01") == 1
        assert [item.action_id for item in await actions.list_active_for_device("sim-01")] == [
            action.action_id
        ]

        action.status = ActionStatus.SUCCEEDED
        action.state_revision_after = 2
        await actions.save(action)
        updated = await actions.get(action.action_id)
        assert updated is not None
        assert updated.status is ActionStatus.SUCCEEDED
        assert updated.state_revision_after == 2
        assert await actions.count_active_for_device("sim-01") == 0
        assert await database.healthy()
        assert await actions.get(uuid4()) is None
    finally:
        await database.dispose()
