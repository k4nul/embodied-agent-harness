from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from eah.domain import (
    ActionRecord,
    CommandEnvelope,
    ConfirmationPolicy,
    RiskLevel,
    arguments_digest,
)
from eah.persistence import (
    ActionRepository,
    CommandRepository,
    ConfirmationRow,
    Database,
    sqlite_url,
)
from eah.policy import ConfirmationError, ConfirmationErrorCode, ConfirmationManager


async def create_action(database: Database) -> tuple[ActionRecord, str]:
    command = CommandEnvelope(
        device_id="sim-01",
        raw_text="서보를 45도로 움직여",
        normalized_text="서보를 45도로 움직여",
        idempotency_key="confirmation-test",
    )
    await CommandRepository(database).add(command)
    arguments = {"angle_deg": 45.0}
    digest = arguments_digest(arguments)
    action = ActionRecord(
        request_id=command.request_id,
        session_id=command.session_id,
        device_id=command.device_id,
        capability_id="device.set_servo_angle",
        tool_name="device_set_servo_angle",
        validated_arguments=arguments,
        arguments_digest=digest,
        risk_level=RiskLevel.MOTION,
        confirmation_policy=ConfirmationPolicy.ALWAYS,
        prompt_version="agent-v1",
        model_name="mock",
        provider_name="mock",
    )
    await ActionRepository(database).add(action)
    return action, digest


async def make_database(tmp_path: Path) -> Database:
    database = Database(sqlite_url(tmp_path / "confirmation.db"))
    await database.initialize()
    return database


@pytest.mark.asyncio
async def test_confirmation_ttl_must_be_positive(tmp_path: Path) -> None:
    database = Database(sqlite_url(tmp_path / "invalid-ttl.db"))
    try:
        with pytest.raises(ValueError, match="TTL"):
            ConfirmationManager(database, ttl_seconds=0)
    finally:
        await database.dispose()


async def issue_token(
    manager: ConfirmationManager,
    action: ActionRecord,
    digest: str,
    *,
    now: datetime | None = None,
) -> str:
    challenge = await manager.issue(
        action_id=action.action_id,
        device_id=action.device_id,
        capability_id=action.capability_id,
        arguments_digest=digest,
        policy_version="policy-v1",
        state_revision=1,
        summary="Move sim-01 servo to 45 degrees",
        now=now,
    )
    return challenge.token


@pytest.mark.asyncio
async def test_token_is_stored_only_as_hash_and_consumed_once(tmp_path: Path) -> None:
    database = await make_database(tmp_path)
    try:
        action, digest = await create_action(database)
        manager = ConfirmationManager(database)
        token = await issue_token(manager, action, digest)

        async with database.session() as session:
            row = (await session.execute(select(ConfirmationRow))).scalar_one()
            assert row.token_hash == manager.token_hash(token)
            assert row.token_hash != token
            assert len(row.token_hash) == 64

        receipt = await manager.consume(
            token,
            action_id=action.action_id,
            device_id=action.device_id,
            capability_id=action.capability_id,
            arguments_digest=digest,
            policy_version="policy-v1",
            revalidated_state_revision=1,
            policy_revalidated=True,
        )
        assert receipt.action_id == action.action_id

        with pytest.raises(ConfirmationError) as replay:
            await manager.consume(
                token,
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=digest,
                policy_version="policy-v1",
                revalidated_state_revision=1,
                policy_revalidated=True,
            )
        assert replay.value.code is ConfirmationErrorCode.REPLAYED
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_expired_token_is_rejected(tmp_path: Path) -> None:
    database = await make_database(tmp_path)
    try:
        action, digest = await create_action(database)
        manager = ConfirmationManager(database, ttl_seconds=60)
        issued_at = datetime(2026, 1, 1, tzinfo=UTC)
        token = await issue_token(manager, action, digest, now=issued_at)

        with pytest.raises(ConfirmationError) as expired:
            await manager.consume(
                token,
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=digest,
                policy_version="policy-v1",
                revalidated_state_revision=1,
                policy_revalidated=True,
                now=issued_at + timedelta(seconds=60),
            )
        assert expired.value.code is ConfirmationErrorCode.EXPIRED
    finally:
        await database.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changed_field", "expected_code"),
    [
        ("action", ConfirmationErrorCode.BINDING_MISMATCH),
        ("device", ConfirmationErrorCode.BINDING_MISMATCH),
        ("capability", ConfirmationErrorCode.BINDING_MISMATCH),
        ("arguments", ConfirmationErrorCode.BINDING_MISMATCH),
        ("policy", ConfirmationErrorCode.POLICY_VERSION_CHANGED),
    ],
)
async def test_token_is_bound_to_action_and_policy(
    tmp_path: Path,
    changed_field: str,
    expected_code: ConfirmationErrorCode,
) -> None:
    database = await make_database(tmp_path)
    try:
        action, digest = await create_action(database)
        manager = ConfirmationManager(database)
        token = await issue_token(manager, action, digest)
        values: dict[str, object] = {
            "action_id": action.action_id,
            "device_id": action.device_id,
            "capability_id": action.capability_id,
            "arguments_digest": digest,
            "policy_version": "policy-v1",
            "revalidated_state_revision": 1,
            "policy_revalidated": True,
        }
        replacements: dict[str, object] = {
            "action": UUID("00000000-0000-0000-0000-000000000001"),
            "device": "sim-02",
            "capability": "device.set_led",
            "arguments": arguments_digest({"angle_deg": 46}),
            "policy": "policy-v2",
        }
        field_names = {
            "action": "action_id",
            "device": "device_id",
            "capability": "capability_id",
            "arguments": "arguments_digest",
            "policy": "policy_version",
        }
        values[field_names[changed_field]] = replacements[changed_field]

        with pytest.raises(ConfirmationError) as mismatch:
            await manager.consume(token, **values)  # type: ignore[arg-type]
        assert mismatch.value.code is expected_code
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_state_change_requires_revalidation_and_is_recorded(tmp_path: Path) -> None:
    database = await make_database(tmp_path)
    try:
        action, digest = await create_action(database)
        manager = ConfirmationManager(database)
        token = await issue_token(manager, action, digest)

        with pytest.raises(ConfirmationError) as not_revalidated:
            await manager.consume(
                token,
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=digest,
                policy_version="policy-v1",
                revalidated_state_revision=2,
                policy_revalidated=False,
            )
        assert not_revalidated.value.code is ConfirmationErrorCode.REVALIDATION_REQUIRED

        receipt = await manager.consume(
            token,
            action_id=action.action_id,
            device_id=action.device_id,
            capability_id=action.capability_id,
            arguments_digest=digest,
            policy_version="policy-v1",
            revalidated_state_revision=2,
            policy_revalidated=True,
        )
        assert receipt.state_changed_since_issue
        assert receipt.revalidated_state_revision == 2
    finally:
        await database.dispose()


@pytest.mark.asyncio
async def test_unknown_token_is_rejected(tmp_path: Path) -> None:
    database = await make_database(tmp_path)
    try:
        action, digest = await create_action(database)
        manager = ConfirmationManager(database)

        with pytest.raises(ConfirmationError) as invalid:
            await manager.consume(
                "not-a-real-token",
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=digest,
                policy_version="policy-v1",
                revalidated_state_revision=1,
                policy_revalidated=True,
            )
        assert invalid.value.code is ConfirmationErrorCode.INVALID
    finally:
        await database.dispose()
