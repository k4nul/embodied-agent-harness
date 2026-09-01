from __future__ import annotations

import asyncio
import importlib
from uuid import uuid4

import pytest

from eah.adapters.base import (
    AdapterError,
    AdapterErrorCode,
    BoundOperation,
    ExecutionContext,
    ProgressEvent,
    VerificationSpec,
    VerificationType,
)
from eah.adapters.ros2 import (
    FakeRos2Transport,
    RclpyTransport,
    Ros2Adapter,
    Ros2AdapterConfig,
    RosActionOutcome,
)


async def _collect(events: list[ProgressEvent], event: ProgressEvent) -> None:
    events.append(event)


def _stop_binding() -> dict[str, object]:
    return {
        "type": "ros2_topic_publish",
        "endpoint": "/robot/stop",
        "interface": "geometry_msgs/msg/Twist",
        "staticMessage": {
            "linear": {"x": 0.0, "y": 0.0, "z": 0.0},
            "angular": {"x": 0.0, "y": 0.0, "z": 0.0},
        },
    }


@pytest.mark.asyncio
async def test_fake_ros_service_and_state_verification() -> None:
    transport = FakeRos2Transport()
    transport.service_results["/robot/get_state"] = {
        "online": True,
        "servo": {"angle_deg": 90},
    }
    adapter = Ros2Adapter(transport, Ros2AdapterConfig("ros-test"))
    await adapter.connect()
    result = await adapter.execute(
        BoundOperation(
            "get_state",
            "ros2",
            {
                "type": "ros2_service",
                "endpoint": "/robot/get_state",
                "interface": "eah_demo_interfaces/srv/GetState",
            },
            True,
        ),
        {},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert result.success
    assert transport.service_calls[0][0] == "/robot/get_state"
    verified = await adapter.verify(
        VerificationSpec(
            VerificationType.STATE_TOLERANCE,
            state_path="servo.angle_deg",
            expected_value=91,
            tolerance=1,
        ),
        {},
    )
    assert verified.success
    await adapter.disconnect()
    assert not transport.connected


@pytest.mark.asyncio
async def test_fake_ros_action_feedback_rejection_and_mapping() -> None:
    transport = FakeRos2Transport()
    transport.action_feedback["/servo/set_angle"] = [{"percent": 25}, {"percent": 100}]
    transport.action_results["/servo/set_angle"] = RosActionOutcome(True, {"angle_deg": 45})
    transport.action_results["/rejected"] = RosActionOutcome(False)
    adapter = Ros2Adapter(transport, Ros2AdapterConfig("ros-test"), stop_binding=_stop_binding())
    await adapter.connect()
    events: list[ProgressEvent] = []
    operation = BoundOperation(
        "set_servo_angle",
        "ros2",
        {
            "type": "ros2_action",
            "endpoint": "/servo/set_angle",
            "interface": "eah_demo_interfaces/action/SetServoAngle",
            "argumentMapping": {"angle_deg": "goal.angle_deg"},
        },
        True,
    )
    result = await adapter.execute(
        operation,
        {"angle_deg": 45},
        ExecutionContext(uuid4()),
        lambda event: _collect(events, event),
    )
    assert result.success
    assert [event.percent for event in events] == [25, 100]
    rejected = await adapter.execute(
        BoundOperation(
            "set_servo_angle",
            "ros2",
            {
                "type": "ros2_action",
                "endpoint": "/rejected",
                "interface": "eah_demo_interfaces/action/SetServoAngle",
            },
        ),
        {"angle_deg": 45},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert rejected.error_code is AdapterErrorCode.ROS_GOAL_REJECTED
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_fake_ros_action_cancel_also_publishes_stop() -> None:
    transport = FakeRos2Transport()
    transport.action_delay_ms = 100
    transport.action_feedback["/move"] = [{"percent": 10}, {"percent": 20}]
    adapter = Ros2Adapter(transport, Ros2AdapterConfig("ros-test"), stop_binding=_stop_binding())
    await adapter.connect()
    action_id = uuid4()
    execution = asyncio.create_task(
        adapter.execute(
            BoundOperation(
                "set_servo_angle",
                "ros2",
                {
                    "type": "ros2_action",
                    "endpoint": "/move",
                    "interface": "eah_demo_interfaces/action/SetServoAngle",
                },
            ),
            {"angle_deg": 20},
            ExecutionContext(action_id),
            lambda _event: asyncio.sleep(0),
        )
    )
    await transport.action_started.wait()
    cancellation = await adapter.cancel(action_id, "test")
    result = await execution
    assert cancellation.accepted
    assert result.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert transport.published[-1][0] == "/robot/stop"
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_ros_stop_and_estop_are_out_of_band_and_latched() -> None:
    transport = FakeRos2Transport()
    adapter = Ros2Adapter(transport, Ros2AdapterConfig("ros-test"), stop_binding=_stop_binding())
    await adapter.connect()
    stop = await adapter.stop_all("test")
    estop = await adapter.emergency_stop("test")
    assert stop.success
    assert estop.success and estop.estop_latched
    rejected = await adapter.execute(
        BoundOperation(
            "set_servo_angle",
            "ros2",
            {
                "type": "ros2_action",
                "endpoint": "/move",
                "interface": "eah_demo_interfaces/action/SetServoAngle",
            },
        ),
        {"angle_deg": 20},
        ExecutionContext(uuid4()),
        lambda _event: asyncio.sleep(0),
    )
    assert rejected.error_code is AdapterErrorCode.ESTOP_LATCHED
    assert (await adapter.snapshot()).state["estop_latched"] is True
    await adapter.disconnect()


@pytest.mark.asyncio
async def test_rclpy_dependency_error_is_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    original_import = importlib.import_module

    def unavailable(name: str, package: str | None = None) -> object:
        if name == "rclpy":
            raise ImportError("injected")
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", unavailable)
    transport = RclpyTransport()
    with pytest.raises(AdapterError) as captured:
        await transport.connect()
    assert captured.value.code is AdapterErrorCode.DEPENDENCY_UNAVAILABLE
