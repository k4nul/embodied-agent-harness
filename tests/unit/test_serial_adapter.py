from __future__ import annotations

import asyncio
from collections.abc import Mapping
from uuid import UUID, uuid4

import pytest

from eah.adapters.base import (
    AdapterErrorCode,
    BoundOperation,
    ExecutionContext,
    ProgressEvent,
    VerificationSpec,
    VerificationType,
)
from eah.adapters.serial import FakeSerialTransport, SerialAdapter, SerialAdapterConfig
from eah.adapters.serial_protocol import decode_frame


def _responder(frame: dict[str, object]) -> dict[str, object] | None:
    if frame.get("type") != "command":
        return None
    operation = frame["operation"]
    arguments = frame["args"]
    result: object
    if operation == "set_servo_angle" and isinstance(arguments, Mapping):
        result = {"angle_deg": arguments["angle_deg"]}
    else:
        result = {"stopped": operation in {"stop_all", "emergency_stop"}}
    return {
        "v": 1,
        "type": "response",
        "seq": frame["seq"],
        "request_id": frame["request_id"],
        "ok": True,
        "result": result,
    }


async def _collect(events: list[ProgressEvent], event: ProgressEvent) -> None:
    events.append(event)


def _config(**values: int) -> SerialAdapterConfig:
    return SerialAdapterConfig(
        "serial-test",
        command_timeout_ms=values.get("command_timeout_ms", 100),
        read_timeout_ms=values.get("read_timeout_ms", 20),
        heartbeat_interval_ms=values.get("heartbeat_interval_ms", 200),
        heartbeat_timeout_ms=values.get("heartbeat_timeout_ms", 500),
        reconnect_initial_ms=1,
        reconnect_max_ms=4,
        reconnect_attempts=3,
        idempotent_retries=values.get("idempotent_retries", 1),
    )


@pytest.mark.asyncio
async def test_serial_execute_correlation_and_telemetry_verification() -> None:
    transport = FakeSerialTransport(_responder)  # type: ignore[arg-type]
    adapter = SerialAdapter(transport, _config())
    await adapter.connect()
    events: list[ProgressEvent] = []
    result = await adapter.execute(
        BoundOperation("set_servo_angle", "serial", idempotent=True),
        {"angle_deg": 45},
        ExecutionContext(uuid4()),
        lambda event: _collect(events, event),
    )
    assert result.success
    assert result.data["angle_deg"] == 45
    assert events[-1].percent == 100
    await transport.emit(
        {
            "v": 1,
            "type": "telemetry",
            "state_revision": 17,
            "state": {
                "online": True,
                "estop_latched": False,
                "servo": {"angle_deg": 45},
            },
        }
    )
    await adapter.wait_for_telemetry(17, 0.2)
    verification = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_TOLERANCE,
            state_path="servo.angle_deg",
            expected_from_argument="angle_deg",
            tolerance=2,
        ),
        {"angle_deg": 45},
    )
    assert verification.success
    assert (await adapter.snapshot()).state_revision == 17
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_timeout_retry_only_when_idempotent() -> None:
    transport = FakeSerialTransport()
    adapter = SerialAdapter(transport, _config(command_timeout_ms=15, idempotent_retries=1))
    await adapter.connect()
    idempotent = await adapter.execute(
        BoundOperation("get_state", "serial", idempotent=True),
        {},
        ExecutionContext(uuid4(), timeout_ms=50),
        lambda _event: asyncio.sleep(0),
    )
    assert idempotent.error_code is AdapterErrorCode.ADAPTER_TIMEOUT
    commands = [frame for frame in transport.writes if frame.get("type") == "command"]
    assert len(commands) == 2
    transport.writes.clear()
    non_idempotent = await adapter.execute(
        BoundOperation("set_servo_angle", "serial", idempotent=False),
        {"angle_deg": 45},
        ExecutionContext(uuid4(), timeout_ms=50),
        lambda _event: asyncio.sleep(0),
    )
    assert non_idempotent.error_code is AdapterErrorCode.ADAPTER_TIMEOUT
    commands = [frame for frame in transport.writes if frame.get("type") == "command"]
    assert len(commands) == 1
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_invalid_duplicate_and_mismatched_response_are_audited() -> None:
    events: list[str] = []

    async def audit(event: str, _payload: object) -> None:
        events.append(event)

    transport = FakeSerialTransport(_responder)  # type: ignore[arg-type]
    adapter = SerialAdapter(transport, _config(), audit=audit)  # type: ignore[arg-type]
    await adapter.connect()
    await transport.emit_raw(b"invalid\n")
    await transport.emit(
        {
            "v": 1,
            "type": "response",
            "seq": 999,
            "request_id": "wrong",
            "ok": True,
            "result": {},
        }
    )
    await asyncio.sleep(0.02)
    assert "serial.invalid_frame" in events
    assert "serial.uncorrelated_response" in events
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_reconnect_uses_bounded_backoff() -> None:
    transport = FakeSerialTransport(_responder)  # type: ignore[arg-type]
    transport.connect_failures = 2
    adapter = SerialAdapter(transport, _config())
    await adapter.connect()
    assert transport.connect_attempts == 3
    assert (await adapter.snapshot()).state["online"] is True
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_stop_and_estop_use_control_operations() -> None:
    transport = FakeSerialTransport(_responder)  # type: ignore[arg-type]
    adapter = SerialAdapter(transport, _config())
    await adapter.connect()
    stop = await adapter.stop_all("test")
    estop = await adapter.emergency_stop("test")
    operations = [
        frame["operation"] for frame in transport.writes if frame.get("type") == "command"
    ]
    assert stop.success
    assert estop.success and estop.estop_latched
    assert operations == ["stop_all", "emergency_stop"]
    rejected = await adapter.execute(
        BoundOperation("set_servo_angle", "serial", idempotent=True),
        {"angle_deg": 20},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert rejected.error_code is AdapterErrorCode.ESTOP_LATCHED
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_cancel_active_command_sends_stop() -> None:
    command_written = asyncio.Event()

    def delayed_responder(frame: dict[str, object]) -> dict[str, object] | None:
        if frame.get("operation") == "stop_all":
            return _responder(frame)
        if frame.get("type") == "command":
            command_written.set()
        return None

    transport = FakeSerialTransport(delayed_responder)  # type: ignore[arg-type]
    adapter = SerialAdapter(transport, _config(command_timeout_ms=500))
    await adapter.connect()
    action_id = uuid4()
    execution = asyncio.create_task(
        adapter.execute(
            BoundOperation("set_servo_angle", "serial", idempotent=False),
            {"angle_deg": 40},
            ExecutionContext(action_id),
            lambda _event: asyncio.sleep(0),
        )
    )
    await command_written.wait()
    cancelled = await adapter.cancel(action_id, "test")
    result = await execution
    assert cancelled.accepted
    assert result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert any(frame.get("operation") == "stop_all" for frame in transport.writes)
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_priority_stop_drops_stale_queued_command() -> None:
    class GatedTransport(FakeSerialTransport):
        def __init__(self) -> None:
            super().__init__(_responder)  # type: ignore[arg-type]
            self.first_write_started = asyncio.Event()
            self.release_first_write = asyncio.Event()
            self._gated = False

        async def write(self, data: bytes) -> None:
            frame = decode_frame(data)
            if frame.get("type") == "command" and not self._gated:
                self._gated = True
                self.first_write_started.set()
                await self.release_first_write.wait()
            await super().write(data)

    transport = GatedTransport()
    adapter = SerialAdapter(transport, _config(command_timeout_ms=500))
    await adapter.connect()
    first = asyncio.create_task(
        adapter.execute(
            BoundOperation("set_servo_angle", "serial", idempotent=False),
            {"angle_deg": 50},
            ExecutionContext(uuid4()),
            lambda _event: asyncio.sleep(0),
        )
    )
    await transport.first_write_started.wait()
    second = asyncio.create_task(
        adapter.execute(
            BoundOperation("set_led", "serial", idempotent=True),
            {"state": True},
            ExecutionContext(uuid4()),
            lambda _event: asyncio.sleep(0),
        )
    )
    await asyncio.sleep(0)
    stop_task = asyncio.create_task(adapter.stop_all("priority test"))
    await asyncio.sleep(0)
    transport.release_first_write.set()
    stop = await stop_task
    first_result, second_result = await asyncio.gather(first, second)
    operations = [
        frame["operation"] for frame in transport.writes if frame.get("type") == "command"
    ]
    assert stop.success
    assert first_result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert second_result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert operations == ["set_servo_angle", "stop_all"]
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_serial_link_loss_attempts_stop_and_audits_failure() -> None:
    audit_events: list[tuple[str, object]] = []

    async def audit(event: str, payload: object) -> None:
        audit_events.append((event, payload))

    transport = FakeSerialTransport(_responder)  # type: ignore[arg-type]
    transport.write_failures = 1
    adapter = SerialAdapter(transport, _config(), audit=audit)  # type: ignore[arg-type]
    await adapter.connect()
    result = await adapter.execute(
        BoundOperation("set_servo_angle", "serial", idempotent=False),
        {"angle_deg": 50},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert result.error_code is AdapterErrorCode.DEVICE_OFFLINE
    assert any(event == "serial.link_loss_stop_attempt" for event, _ in audit_events)
    assert transport.connect_attempts == 2
    await adapter.disconnect()


def test_serial_config_rejects_unsafe_timing() -> None:
    with pytest.raises(ValueError, match="exceed"):
        SerialAdapterConfig(
            "bad",
            heartbeat_interval_ms=100,
            heartbeat_timeout_ms=100,
        )
    assert UUID(int=0).int == 0
