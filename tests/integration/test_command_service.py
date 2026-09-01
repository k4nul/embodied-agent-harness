from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio

from eah.adapters.simulator import SimulatorAdapter, SimulatorConfig
from eah.agent import MockAIProvider
from eah.audit import AuditLog
from eah.capabilities import CapabilityRegistry
from eah.domain import ActionRecord, ActionStatus, ActorType, InvalidActionTransition
from eah.persistence import ActionRepository, CommandRepository, Database, sqlite_url
from eah.policy import ConfirmationManager, PolicyEngine
from eah.runtime import EventBus, ExecutionSupervisor
from eah.runtime.service import (
    CommandService,
    CommandServiceError,
    PolicyPreExecutionValidator,
)
from eah.safety import SafetySupervisor


@dataclass
class Harness:
    service: CommandService
    simulator: SimulatorAdapter
    actions: ActionRepository
    audit: AuditLog
    database: Database
    supervisor: ExecutionSupervisor


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> Harness:
    database = Database(sqlite_url(tmp_path / "test.db"))
    await database.initialize()
    actions = ActionRepository(database)
    commands = CommandRepository(database)
    audit = AuditLog(database)
    registry = CapabilityRegistry.load("capabilities", "devices")
    simulator = SimulatorAdapter(SimulatorConfig(step_delay_ms=20, servo_steps=10))

    async def update(action: ActionRecord) -> None:
        await actions.save(action)
        await audit.append(
            "action.status_changed",
            actor_type=ActorType.SYSTEM,
            payload={"status": action.status.value},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

    policy = PolicyEngine(registry)
    supervisor = ExecutionSupervisor(
        {"sim-01": simulator},
        EventBus(),
        action_update_hook=update,
        pre_execution_validator=PolicyPreExecutionValidator(policy, audit),
    )
    await supervisor.connect()
    provider = MockAIProvider()
    service = CommandService(
        registry=registry,
        policy=policy,
        confirmation=ConfirmationManager(database),
        execution=supervisor,
        safety=SafetySupervisor(supervisor),
        provider=provider,
        prompt_version=provider.prompt_version,
        commands=commands,
        actions=actions,
        audit=audit,
    )
    value = Harness(service, simulator, actions, audit, database, supervisor)
    yield value
    await supervisor.shutdown(1)
    await database.dispose()


@pytest.mark.asyncio
async def test_led_end_to_end_and_idempotency(harness: Harness) -> None:
    key = str(uuid4())
    response = await harness.service.text_command(
        device_id="sim-01", text="LED 켜줘", idempotency_key=key
    )
    assert response.status == ActionStatus.SUCCEEDED
    assert response.result is not None
    assert (await harness.supervisor.snapshot("sim-01")).led.on
    replay = await harness.service.text_command(
        device_id="sim-01", text="LED 켜줘", idempotency_key=key
    )
    assert replay.action_id == response.action_id
    assert replay.idempotent_replay
    with pytest.raises(CommandServiceError) as conflict:
        await harness.service.text_command(device_id="sim-01", text="LED 꺼줘", idempotency_key=key)
    assert conflict.value.error_code == "IDEMPOTENCY_KEY_CONFLICT"
    assert (await harness.supervisor.snapshot("sim-01")).led.on
    assert (await harness.audit.verify()).valid


@pytest.mark.asyncio
async def test_motion_requires_one_time_confirmation(harness: Harness) -> None:
    before = (await harness.supervisor.snapshot("sim-01")).servo.angle_deg
    response = await harness.service.text_command(
        device_id="sim-01",
        text="서보를 45도로 움직여",
        idempotency_key=str(uuid4()),
    )
    assert response.status == ActionStatus.AWAITING_CONFIRMATION
    assert response.confirmation is not None
    assert response.action_id is not None
    assert (await harness.supervisor.snapshot("sim-01")).servo.angle_deg == before
    token = response.confirmation.token
    confirmed = await harness.service.confirm_action(response.action_id, token)
    assert confirmed.status == ActionStatus.SUCCEEDED
    assert (await harness.supervisor.snapshot("sim-01")).servo.angle_deg == 45
    with pytest.raises(CommandServiceError, match="확인을 기다리는 상태"):
        await harness.service.confirm_action(response.action_id, token)


@pytest.mark.asyncio
async def test_stop_fast_path_aborts_active_motion(harness: Harness) -> None:
    request = await harness.service.text_command(
        device_id="sim-01",
        text="서보를 45도로 움직여",
        idempotency_key=str(uuid4()),
    )
    assert request.action_id is not None and request.confirmation is not None
    confirmation_task = asyncio.create_task(
        harness.service.confirm_action(request.action_id, request.confirmation.token)
    )
    for _ in range(100):
        active = await harness.supervisor.active_action_ids("sim-01")
        if active:
            break
        await asyncio.sleep(0.005)
    stop = await asyncio.wait_for(
        harness.service.text_command(device_id="sim-01", text="멈춰", idempotency_key=str(uuid4())),
        timeout=0.2,
    )
    motion = await confirmation_task
    assert stop.status == ActionStatus.SUCCEEDED
    assert motion.status == ActionStatus.ABORTED
    assert not (await harness.supervisor.snapshot("sim-01")).estop_latched


@pytest.mark.asyncio
async def test_emergency_stop_latches_and_future_motion_is_rejected(harness: Harness) -> None:
    stopped = await harness.service.text_command(
        device_id="sim-01", text="비상 정지", idempotency_key=str(uuid4())
    )
    assert stopped.status == ActionStatus.SUCCEEDED
    assert (await harness.supervisor.snapshot("sim-01")).estop_latched
    motion = await harness.service.text_command(
        device_id="sim-01",
        text="서보를 45도로 움직여",
        idempotency_key=str(uuid4()),
    )
    assert motion.status == ActionStatus.REJECTED
    assert motion.policy_decision is not None
    assert "estop" in " ".join(motion.policy_decision.rule_ids).lower()


@pytest.mark.asyncio
async def test_command_service_persists_invalid_transition_before_reraising(
    harness: Harness,
) -> None:
    response = await harness.service.text_command(
        device_id="sim-01",
        text="LED 켜줘",
        idempotency_key=str(uuid4()),
    )
    assert response.action_id is not None
    action = await harness.actions.get(response.action_id)
    assert action is not None and action.status is ActionStatus.SUCCEEDED

    with pytest.raises(InvalidActionTransition, match="SUCCEEDED -> EXECUTING"):
        await harness.service._transition(action, ActionStatus.EXECUTING)

    events = await harness.audit.list_events(action_id=action.action_id)
    invalid = [event for event in events if event.event_type == "action.invalid_transition"]
    assert len(invalid) == 1
    assert invalid[0].payload["from_status"] == "SUCCEEDED"
    assert invalid[0].payload["to_status"] == "EXECUTING"
    assert (await harness.audit.verify()).valid
