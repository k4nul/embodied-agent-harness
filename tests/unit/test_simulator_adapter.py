from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from eah.adapters.base import (
    AdapterErrorCode,
    BoundOperation,
    ExecutionContext,
    ProgressEvent,
    VerificationSpec,
    VerificationType,
)
from eah.adapters.simulator import SimulatorAdapter, SimulatorConfig


async def _collect(events: list[ProgressEvent], event: ProgressEvent) -> None:
    events.append(event)


@pytest.mark.asyncio
async def test_simulator_led_distance_and_verification() -> None:
    adapter = SimulatorAdapter()
    await adapter.connect()
    events: list[ProgressEvent] = []
    result = await adapter.execute(
        BoundOperation("set_led", "simulator", idempotent=True),
        {"state": True},
        ExecutionContext(uuid4()),
        lambda event: _collect(events, event),
    )
    assert result.success
    assert result.data["on"] is True
    assert events[-1].percent == 100.0
    verification = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_EQUALS,
            state_path="led.on",
            expected_from_argument="state",
        ),
        {"state": True},
    )
    assert verification.success

    distance = await adapter.execute(
        BoundOperation("read_distance", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda event: _collect(events, event),
    )
    assert distance.data["distance_m"] == 1.2


@pytest.mark.asyncio
async def test_simulator_servo_progress_and_cancellation() -> None:
    adapter = SimulatorAdapter(SimulatorConfig(step_delay_ms=20, servo_steps=8))
    events: list[ProgressEvent] = []
    progress_received = asyncio.Event()

    async def collect_and_signal(event: ProgressEvent) -> None:
        events.append(event)
        progress_received.set()

    context = ExecutionContext(uuid4(), timeout_ms=2_000)
    execution = asyncio.create_task(
        adapter.execute(
            BoundOperation("set_servo_angle", "simulator", idempotent=True),
            {"angle_deg": 45},
            context,
            collect_and_signal,
        )
    )
    await progress_received.wait()
    cancellation = await adapter.cancel(context.action_id, "test")
    result = await execution
    assert cancellation.accepted
    assert not result.success
    assert result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    state = await adapter.snapshot()
    assert state.state["motion_state"] == "IDLE"


@pytest.mark.asyncio
async def test_simulator_obstacle_estop_and_reset_restrictions() -> None:
    adapter = SimulatorAdapter()
    await adapter.set_obstacle(True)
    blocked = await adapter.execute(
        BoundOperation("set_servo_angle", "simulator", idempotent=True),
        {"angle_deg": 25},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert blocked.error_code is AdapterErrorCode.PRECONDITION_FAILED
    led_is_not_motion = await adapter.execute(
        BoundOperation("set_led", "simulator", idempotent=True),
        {"state": True},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert led_is_not_motion.success
    await adapter.set_obstacle(False)
    estop = await adapter.emergency_stop("test")
    assert estop.estop_latched
    rejected = await adapter.execute(
        BoundOperation("set_led", "simulator", idempotent=True),
        {"state": True},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert rejected.error_code is AdapterErrorCode.ESTOP_LATCHED
    with pytest.raises(PermissionError):
        await adapter.reset_estop(simulator_only=False)
    await adapter.reset_estop(simulator_only=True)
    assert (await adapter.snapshot()).state["estop_latched"] is False

    production = SimulatorAdapter(SimulatorConfig(environment="production"))
    with pytest.raises(PermissionError):
        await production.inject_failure("verification")
    with pytest.raises(PermissionError):
        await production.reset_estop(simulator_only=True)


@pytest.mark.asyncio
async def test_simulator_timeout_and_verification_fault() -> None:
    adapter = SimulatorAdapter()
    await adapter.inject_failure("timeout")
    timed_out = await adapter.execute(
        BoundOperation("get_state", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4(), timeout_ms=10),
        lambda _event: asyncio.sleep(0),
    )
    assert timed_out.error_code is AdapterErrorCode.ADAPTER_TIMEOUT
    await adapter.inject_failure("verification")
    failed = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_TOLERANCE,
            state_path="servo.angle_deg",
            expected_from_argument="angle_deg",
            tolerance=2,
        ),
        {"angle_deg": 90},
    )
    assert not failed.success


@pytest.mark.asyncio
async def test_simulator_snapshot_is_not_mutable_alias() -> None:
    adapter = SimulatorAdapter()
    snapshot = await adapter.snapshot()
    assert isinstance(snapshot.state["led"], Mapping)
    mutable = dict(snapshot.state)
    mutable["online"] = False
    assert (await adapter.snapshot()).state["online"] is True


def test_simulator_config_rejects_invalid_timing() -> None:
    with pytest.raises(ValueError, match="negative"):
        SimulatorConfig(step_delay_ms=-1)
    with pytest.raises(ValueError, match="positive"):
        SimulatorConfig(servo_steps=0)


@pytest.mark.asyncio
async def test_simulator_rejects_invalid_operations_and_unhealthy_state() -> None:
    async def run(
        adapter: SimulatorAdapter, operation: str, arguments: dict[str, object]
    ) -> AdapterErrorCode | None:
        result = await adapter.execute(
            BoundOperation(operation, "simulator", idempotent=True),
            arguments,  # type: ignore[arg-type]
            ExecutionContext(uuid4()),
            lambda _event: asyncio.sleep(0),
        )
        return result.error_code

    offline = SimulatorAdapter(initial_state={"online": False})
    assert await run(offline, "get_state", {}) is AdapterErrorCode.DEVICE_OFFLINE
    controller = SimulatorAdapter(initial_state={"controller_ready": False})
    assert await run(controller, "set_led", {"state": True}) is AdapterErrorCode.PRECONDITION_FAILED
    distance = SimulatorAdapter(
        initial_state={"distance_sensor": {"distance_m": 1.0, "healthy": False}}
    )
    assert await run(distance, "read_distance", {}) is AdapterErrorCode.PRECONDITION_FAILED
    servo = SimulatorAdapter(initial_state={"servo": {"angle_deg": "unknown", "healthy": False}})
    assert (
        await run(servo, "set_servo_angle", {"angle_deg": 30})
        is AdapterErrorCode.PRECONDITION_FAILED
    )
    adapter = SimulatorAdapter()
    assert await run(adapter, "set_led", {"state": "yes"}) is AdapterErrorCode.INVALID_ARGUMENTS
    assert (
        await run(adapter, "set_servo_angle", {"angle_deg": True})
        is AdapterErrorCode.INVALID_ARGUMENTS
    )
    assert (
        await run(adapter, "set_servo_angle", {"angle_deg": 181})
        is AdapterErrorCode.INVALID_ARGUMENTS
    )
    assert await run(adapter, "unknown", {}) is AdapterErrorCode.UNSUPPORTED_OPERATION


@pytest.mark.asyncio
async def test_simulator_control_bindings_lifecycle_and_dev_hook_errors() -> None:
    adapter = SimulatorAdapter()
    await adapter.disconnect()
    assert (await adapter.snapshot()).state["online"] is False
    await adapter.connect()
    assert (await adapter.snapshot()).state["controller_ready"] is True
    await adapter.inject_failure("execution")
    failed = await adapter.execute(
        BoundOperation("get_state", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert failed.error_code is AdapterErrorCode.EXECUTION_FAILED
    stopped = await adapter.execute(
        BoundOperation("stop_all", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert stopped.success
    emergency = await adapter.execute(
        BoundOperation("emergency_stop", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert emergency.success
    assert not (await adapter.cancel(uuid4(), "missing")).accepted
    with pytest.raises(ValueError, match="unknown"):
        await adapter.inject_failure("unknown")
    with pytest.raises(ValueError, match="negative"):
        await adapter.set_distance(-1)


@pytest.mark.asyncio
async def test_persistent_simulator_state_reset_and_fault_cross_instances(tmp_path: Path) -> None:
    state_path = tmp_path / "simulator.json"
    first = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    await first.connect()
    await first.set_distance(0.15)
    await first.emergency_stop("local physical E-Stop")

    second = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    await second.connect()
    persisted = await second.snapshot()
    assert persisted.state["estop_latched"] is True
    assert persisted.state["distance_sensor"] == {"distance_m": 0.15, "healthy": True}

    await second.reset_estop(simulator_only=True)
    await second.inject_failure("execution")
    third = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    await third.connect()
    assert (await third.snapshot()).state["estop_latched"] is False
    failed = await third.execute(
        BoundOperation("get_state", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert failed.error_code is AdapterErrorCode.EXECUTION_FAILED
    assert state_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_process_shared_stop_generation_interrupts_servo(tmp_path: Path) -> None:
    state_path = tmp_path / "simulator.json"
    moving = SimulatorAdapter(
        SimulatorConfig(state_path=state_path, step_delay_ms=30, servo_steps=20)
    )
    control = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    await moving.connect()
    progress_received = asyncio.Event()

    async def progress(_event: ProgressEvent) -> None:
        progress_received.set()

    execution = asyncio.create_task(
        moving.execute(
            BoundOperation("set_servo_angle", "simulator", idempotent=True),
            {"angle_deg": 20},
            ExecutionContext(uuid4(), timeout_ms=2_000),
            progress,
        )
    )
    await progress_received.wait()
    await control.connect()
    await control.stop_all("separate local CLI process")
    result = await execution

    assert result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert (await moving.snapshot()).state["motion_state"] == "IDLE"


@pytest.mark.asyncio
async def test_persisted_development_fault_is_inert_in_production(tmp_path: Path) -> None:
    state_path = tmp_path / "simulator.json"
    development = SimulatorAdapter(SimulatorConfig(state_path=state_path))
    await development.connect()
    await development.inject_failure("execution")
    production = SimulatorAdapter(SimulatorConfig(state_path=state_path, environment="production"))
    await production.connect()

    result = await production.execute(
        BoundOperation("get_state", "simulator", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )

    assert result.success is True


@pytest.mark.asyncio
async def test_simulator_verification_missing_and_nonnumeric_values() -> None:
    adapter = SimulatorAdapter()
    missing_path = await adapter.verify(VerificationSpec(VerificationType.STATE_EQUALS), {})
    assert not missing_path.success
    absent = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_EQUALS,
            state_path="missing.path",
            expected_value=True,
        ),
        {},
    )
    assert not absent.success
    nonnumeric = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_TOLERANCE,
            state_path="motion_state",
            expected_value="IDLE",
            tolerance=1,
        ),
        {},
    )
    assert not nonnumeric.success
