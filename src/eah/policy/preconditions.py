"""Named, deterministic precondition handlers.

Capability YAML may name handlers from this closed registry. It never contains
Python expressions and no expression evaluation is performed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from eah.domain import DeviceSnapshot


@dataclass(frozen=True, slots=True)
class PreconditionResult:
    precondition_id: str
    satisfied: bool
    reason: str


PreconditionHandler = Callable[[DeviceSnapshot], bool]


PRECONDITION_HANDLERS: dict[str, PreconditionHandler] = {
    "device.online": lambda snapshot: snapshot.online,
    "device.estop_released": lambda snapshot: not snapshot.estop_latched,
    "device.controller_ready": lambda snapshot: snapshot.controller_ready,
    "device.obstacle_clear": lambda snapshot: snapshot.obstacle_clear,
    "device.servo_healthy": lambda snapshot: snapshot.servo.healthy,
    "device.distance_sensor_healthy": lambda snapshot: snapshot.distance_sensor.healthy,
    "device.localization_valid": lambda snapshot: snapshot.localization_valid,
}


def evaluate_precondition(precondition_id: str, snapshot: DeviceSnapshot) -> PreconditionResult:
    try:
        handler = PRECONDITION_HANDLERS[precondition_id]
    except KeyError as error:
        raise KeyError(f"unknown precondition handler: {precondition_id}") from error
    satisfied = handler(snapshot)
    return PreconditionResult(
        precondition_id=precondition_id,
        satisfied=satisfied,
        reason=(
            f"{precondition_id} satisfied" if satisfied else f"{precondition_id} not satisfied"
        ),
    )
