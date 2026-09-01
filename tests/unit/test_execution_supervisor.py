from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from eah.adapters.simulator import SimulatorAdapter, SimulatorConfig
from eah.audit import AuditLog
from eah.capabilities import CapabilityRegistry
from eah.capabilities.models import CapabilityManifest, DeviceCapabilityBinding
from eah.domain import (
    ActionRecord,
    ActionStatus,
    ActorType,
    ConfirmationPolicy,
    ErrorCode,
    InvalidActionTransition,
    InvalidTransitionEvent,
    RiskLevel,
    arguments_digest,
)
from eah.persistence import Database, sqlite_url
from eah.policy import PolicyEngine
from eah.runtime import EventBus, ExecutionSupervisor
from eah.runtime.service import PolicyPreExecutionValidator


def capability(
    operation: str,
    *,
    risk: str = "LOW_RISK",
    verification: dict[str, Any] | None = None,
    timeout_ms: int = 1_000,
) -> tuple[CapabilityManifest, DeviceCapabilityBinding]:
    cap_id = f"device.{operation}"
    properties: dict[str, Any] = {}
    required: list[str] = []
    if operation == "set_led":
        properties = {"state": {"type": "boolean"}}
        required = ["state"]
    elif operation == "set_servo_angle":
        properties = {"angle_deg": {"type": "number", "minimum": 0, "maximum": 180}}
        required = ["angle_deg"]
    manifest = CapabilityManifest.model_validate(
        {
            "apiVersion": "eah/v1",
            "kind": "Capability",
            "metadata": {"id": cap_id, "version": "1.0.0", "displayName": cap_id},
            "spec": {
                "description": cap_id,
                "riskLevel": risk,
                "tool": {
                    "name": cap_id.replace(".", "_"),
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                        "additionalProperties": False,
                    },
                },
                "policy": {"confirmation": "NEVER", "preconditions": []},
                "execution": {
                    "timeoutMs": timeout_ms,
                    "cancellable": True,
                    "idempotent": True,
                    "retries": 0,
                },
                "verification": verification or {"type": "NONE"},
            },
        }
    )
    binding = DeviceCapabilityBinding.model_validate(
        {"capabilityId": cap_id, "binding": {"operation": operation}}
    )
    return manifest, binding


def action_for(manifest: CapabilityManifest, arguments: dict[str, Any]) -> ActionRecord:
    return ActionRecord(
        request_id=uuid4(),
        session_id=uuid4(),
        device_id="sim-01",
        capability_id=manifest.capability_id,
        tool_name=manifest.tool_name,
        validated_arguments=arguments,
        arguments_digest=arguments_digest(arguments),
        risk_level=RiskLevel(manifest.spec.risk_level),
        confirmation_policy=ConfirmationPolicy(manifest.spec.policy.confirmation),
        status=ActionStatus.VALIDATING,
        prompt_version="test",
        model_name="mock",
        provider_name="mock",
    )


@pytest.mark.asyncio
async def test_supervisor_executes_and_verifies_led() -> None:
    adapter = SimulatorAdapter()
    bus = EventBus()
    updates: list[ActionStatus] = []

    async def updated(action: ActionRecord) -> None:
        updates.append(action.status)

    supervisor = ExecutionSupervisor({"sim-01": adapter}, bus, action_update_hook=updated)
    await supervisor.connect()
    manifest, binding = capability(
        "set_led",
        verification={
            "type": "STATE_EQUALS",
            "statePath": "led.on",
            "expectedFromArgument": "state",
        },
    )
    action = action_for(manifest, {"state": True})
    result = await supervisor.execute(action, manifest, binding)
    assert result.success
    assert action.status is ActionStatus.SUCCEEDED
    assert ActionStatus.VERIFYING in updates
    assert (await supervisor.snapshot("sim-01")).led.on is True
    await supervisor.shutdown(1)


@pytest.mark.asyncio
async def test_supervisor_reports_verification_failure() -> None:
    adapter = SimulatorAdapter()
    await adapter.inject_failure("verification")
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability(
        "set_led",
        verification={
            "type": "STATE_EQUALS",
            "statePath": "led.on",
            "expectedFromArgument": "state",
        },
    )
    action = action_for(manifest, {"state": True})
    result = await supervisor.execute(action, manifest, binding)
    assert not result.success
    assert action.error_code is ErrorCode.VERIFICATION_FAILED
    assert action.status is ActionStatus.FAILED


@pytest.mark.asyncio
async def test_supervisor_cancellation_and_stop_priority() -> None:
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=50, servo_steps=20))
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability(
        "set_servo_angle",
        risk="MOTION",
        verification={
            "type": "STATE_TOLERANCE",
            "statePath": "servo.angle_deg",
            "expectedFromArgument": "angle_deg",
            "tolerance": 2,
        },
        timeout_ms=3_000,
    )
    action = action_for(manifest, {"angle_deg": 10})
    task = asyncio.create_task(supervisor.execute(action, manifest, binding))
    for _ in range(100):
        if action.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.005)
    stop = await asyncio.wait_for(supervisor.stop_all("sim-01"), timeout=0.2)
    result = await task
    assert stop.success
    assert not result.success
    assert action.status is ActionStatus.ABORTED
    assert not (await supervisor.snapshot("sim-01")).estop_latched


@pytest.mark.asyncio
async def test_emergency_stop_latches_and_blocks_motion() -> None:
    adapter = SimulatorAdapter()
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    stop = await supervisor.emergency_stop("sim-01")
    assert stop.estop_latched
    manifest, binding = capability("set_servo_angle", risk="MOTION")
    action = action_for(manifest, {"angle_deg": 45})
    result = await supervisor.execute(action, manifest, binding)
    assert not result.success
    assert result.error_code is ErrorCode.ESTOP_LATCHED


@pytest.mark.asyncio
async def test_supervisor_timeout_is_normalized() -> None:
    adapter = SimulatorAdapter()
    await adapter.inject_failure("timeout")
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability("set_led", timeout_ms=20)
    action = action_for(manifest, {"state": True})

    result = await supervisor.execute(action, manifest, binding)

    assert result.success is False
    assert result.timed_out is True
    assert result.error_code is ErrorCode.ADAPTER_TIMEOUT
    assert action.status is ActionStatus.FAILED
    await supervisor.shutdown(1)


@pytest.mark.asyncio
async def test_supervisor_explicit_cancellation_reaches_terminal_state() -> None:
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=30, servo_steps=20))
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability("set_servo_angle", risk="MOTION", timeout_ms=3_000)
    action = action_for(manifest, {"angle_deg": 10})
    running = asyncio.create_task(supervisor.execute(action, manifest, binding))
    for _ in range(100):
        if action.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.005)

    assert await supervisor.cancel(action, "operator cancelled") is True
    result = await running

    assert result.cancelled is True
    assert action.status is ActionStatus.CANCELLED
    await supervisor.shutdown(1)


@pytest.mark.asyncio
async def test_supervisor_serializes_two_actions_for_one_device() -> None:
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=15, servo_steps=10))
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability("set_servo_angle", risk="MOTION", timeout_ms=3_000)
    first = action_for(manifest, {"angle_deg": 30})
    second = action_for(manifest, {"angle_deg": 60})
    first_task = asyncio.create_task(supervisor.execute(first, manifest, binding))
    for _ in range(100):
        if first.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.002)
    second_task = asyncio.create_task(supervisor.execute(second, manifest, binding))
    await asyncio.sleep(0.02)

    assert second.status is ActionStatus.QUEUED
    assert await supervisor.active_action_ids("sim-01") == [first.action_id]
    assert (await first_task).success is True
    assert (await second_task).success is True
    assert first.status is ActionStatus.SUCCEEDED
    assert second.status is ActionStatus.SUCCEEDED
    await supervisor.shutdown(1)


@pytest.mark.asyncio
async def test_pre_execution_policy_denies_queued_action_after_state_revision_change(
    tmp_path: Path,
) -> None:
    database = Database(sqlite_url(tmp_path / "pre-execution.db"))
    await database.initialize()
    audit = AuditLog(database)
    registry = CapabilityRegistry.load("capabilities", "devices")
    policy = PolicyEngine(registry)
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=50))
    supervisor = ExecutionSupervisor(
        {"sim-01": adapter},
        EventBus(),
        pre_execution_validator=PolicyPreExecutionValidator(policy, audit),
    )
    await supervisor.connect()
    manifest = registry.get("device.set_led")
    binding = registry.binding_for("sim-01", manifest.capability_id)
    initial = await supervisor.snapshot("sim-01")
    first = action_for(manifest, {"state": True})
    second = action_for(manifest, {"state": False})
    for candidate in (first, second):
        candidate.state_revision_before = initial.state_revision
        candidate.policy_decision = policy.evaluate(
            candidate.capability_id,
            candidate.validated_arguments,
            initial,
            device_id=candidate.device_id,
        )

    first_task = asyncio.create_task(
        supervisor.execute(
            first,
            manifest,
            binding,
            expected_state_revision=initial.state_revision,
        )
    )
    for _ in range(100):
        if first.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.002)
    second_task = asyncio.create_task(
        supervisor.execute(
            second,
            manifest,
            binding,
            expected_state_revision=initial.state_revision,
        )
    )

    assert (await first_task).success is True
    second_result = await second_task
    assert second_result.success is False
    assert second_result.error_code is ErrorCode.POLICY_DENIED
    assert second.status is ActionStatus.FAILED
    assert second.policy_decision is not None
    assert "state.revision_current" in second.policy_decision.rule_ids
    assert (await supervisor.snapshot("sim-01")).led.on is True
    assert (await audit.verify()).valid
    await supervisor.shutdown(1)
    await database.dispose()


@pytest.mark.asyncio
async def test_pre_execution_policy_denies_policy_version_change(tmp_path: Path) -> None:
    database = Database(sqlite_url(tmp_path / "policy-version.db"))
    await database.initialize()
    audit = AuditLog(database)
    registry = CapabilityRegistry.load("capabilities", "devices")
    policy = PolicyEngine(registry)
    adapter = SimulatorAdapter()
    supervisor = ExecutionSupervisor(
        {"sim-01": adapter},
        EventBus(),
        pre_execution_validator=PolicyPreExecutionValidator(policy, audit),
    )
    await supervisor.connect()
    manifest = registry.get("device.set_led")
    binding = registry.binding_for("sim-01", manifest.capability_id)
    snapshot = await supervisor.snapshot("sim-01")
    action = action_for(manifest, {"state": True})
    action.policy_decision = policy.evaluate(
        action.capability_id,
        action.validated_arguments,
        snapshot,
        device_id=action.device_id,
    )
    policy.config.policy_version = "eah-policy-v2"

    result = await supervisor.execute(
        action,
        manifest,
        binding,
        expected_state_revision=snapshot.state_revision,
    )

    assert result.success is False
    assert result.error_code is ErrorCode.POLICY_DENIED
    assert action.policy_decision is not None
    assert "policy.version_unchanged" in action.policy_decision.rule_ids
    assert (await supervisor.snapshot("sim-01")).led.on is False
    await supervisor.shutdown(1)
    await database.dispose()


@pytest.mark.asyncio
async def test_supervisor_persists_invalid_transition_before_reraising(tmp_path: Path) -> None:
    database = Database(sqlite_url(tmp_path / "invalid-transition.db"))
    await database.initialize()
    audit = AuditLog(database)

    async def persist_invalid_transition(
        action: ActionRecord, event: InvalidTransitionEvent
    ) -> None:
        await audit.append(
            event.event_type,
            actor_type=ActorType.SYSTEM,
            payload={
                "from_status": event.from_status.value,
                "to_status": event.to_status.value,
                "reason": event.reason,
            },
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

    adapter = SimulatorAdapter()
    supervisor = ExecutionSupervisor(
        {"sim-01": adapter},
        EventBus(),
        invalid_transition_hook=persist_invalid_transition,
    )
    await supervisor.connect()
    manifest, binding = capability("set_led")
    action = action_for(manifest, {"state": True})
    action.status = ActionStatus.SUCCEEDED

    with pytest.raises(InvalidActionTransition, match="SUCCEEDED -> EXECUTING"):
        await supervisor.execute(action, manifest, binding)

    events = await audit.list_events(action_id=action.action_id)
    assert len(events) == 1
    assert events[0].event_type == "action.invalid_transition"
    assert events[0].payload["from_status"] == "SUCCEEDED"
    assert events[0].payload["to_status"] == "EXECUTING"
    assert (await audit.verify()).valid
    await supervisor.shutdown(1)
    await database.dispose()


@pytest.mark.asyncio
async def test_shutdown_rejects_new_work_stops_and_disconnects_adapter() -> None:
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=30, servo_steps=20))
    supervisor = ExecutionSupervisor({"sim-01": adapter}, EventBus())
    await supervisor.connect()
    manifest, binding = capability("set_servo_angle", risk="MOTION", timeout_ms=3_000)
    active = action_for(manifest, {"angle_deg": 120})
    running = asyncio.create_task(supervisor.execute(active, manifest, binding))
    for _ in range(100):
        if active.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.005)

    await supervisor.shutdown(1)
    result = await running
    rejected = action_for(manifest, {"angle_deg": 30})
    after_shutdown = await supervisor.execute(rejected, manifest, binding)

    assert supervisor.accepting is False
    assert result.success is False
    assert after_shutdown.error_code is ErrorCode.DEVICE_BUSY
    assert (await adapter.snapshot()).state["online"] is False


@pytest.mark.asyncio
async def test_process_shared_stop_and_estop_reach_safe_terminal_states(tmp_path: Path) -> None:
    state_path = tmp_path / "shared-simulator.json"
    primary = SimulatorAdapter(
        SimulatorConfig(state_path=state_path, step_delay_ms=25, servo_steps=20)
    )
    external_control = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    supervisor = ExecutionSupervisor({"sim-01": primary}, EventBus())
    await supervisor.connect()
    await external_control.connect()
    manifest, binding = capability("set_servo_angle", risk="MOTION", timeout_ms=3_000)

    stopped_action = action_for(manifest, {"angle_deg": 30})
    stopped_task = asyncio.create_task(supervisor.execute(stopped_action, manifest, binding))
    for _ in range(100):
        if stopped_action.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.005)
    await external_control.stop_all("local CLI stop")
    stopped_result = await stopped_task
    assert stopped_result.error_code is ErrorCode.EXECUTION_CANCELLED
    assert stopped_action.status is ActionStatus.CANCELLED

    aborted_action = action_for(manifest, {"angle_deg": 120})
    aborted_task = asyncio.create_task(supervisor.execute(aborted_action, manifest, binding))
    for _ in range(100):
        if aborted_action.status is ActionStatus.EXECUTING:
            break
        await asyncio.sleep(0.005)
    await external_control.emergency_stop("local physical E-Stop")
    aborted_result = await aborted_task
    assert aborted_result.error_code is ErrorCode.ESTOP_LATCHED
    assert aborted_action.status is ActionStatus.ABORTED
    await supervisor.shutdown(1)
