"""Deterministic in-memory adapter used for development and end-to-end tests."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import tempfile
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast
from uuid import UUID

from eah.adapters.base import (
    AdapterErrorCode,
    BoundOperation,
    CancellationResult,
    DeviceSnapshot,
    ExecutionContext,
    ExecutionResult,
    JSONMapping,
    JSONValue,
    ProgressCallback,
    ProgressEvent,
    StopResult,
    VerificationResult,
    VerificationSpec,
    VerificationType,
    utc_now,
)


@dataclass(frozen=True, slots=True)
class SimulatorConfig:
    """Trusted simulator behavior configuration."""

    device_id: str = "sim-01"
    step_delay_ms: int = 35
    servo_steps: int = 5
    environment: str = "development"
    state_path: Path | None = None

    def __post_init__(self) -> None:
        if self.step_delay_ms < 0:
            raise ValueError("step_delay_ms cannot be negative")
        if self.servo_steps < 1:
            raise ValueError("servo_steps must be positive")


def _default_state() -> dict[str, JSONValue]:
    return {
        "online": True,
        "controller_ready": True,
        "estop_latched": False,
        "motion_state": "IDLE",
        "led": {"on": False},
        "servo": {"angle_deg": 90.0, "healthy": True},
        "distance_sensor": {"distance_m": 1.2, "healthy": True},
        "obstacle_clear": True,
        "stop_generation": 0,
        "state_revision": 1,
    }


class _PersistentState:
    """Small process-shared simulator store guarded by an advisory file lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def read(self) -> tuple[dict[str, JSONValue], set[str]]:
        with self._lock():
            return self._read_unlocked()

    def update(
        self,
        *,
        values: Mapping[str, JSONValue] | None = None,
        nested: tuple[str, str, JSONValue] | None = None,
        increment_stop: bool = False,
    ) -> tuple[dict[str, JSONValue], set[str]]:
        with self._lock():
            state, faults = self._read_unlocked()
            changed = False
            if values is not None:
                changed = any(state.get(key) != value for key, value in values.items())
                state.update(values)
            if nested is not None:
                container, key, value = nested
                current = state.get(container)
                child = dict(current) if isinstance(current, Mapping) else {}
                changed = changed or child.get(key) != value
                child[key] = value
                state[container] = cast(JSONValue, child)
            if increment_stop:
                generation = state.get("stop_generation", 0)
                current_generation = (
                    generation
                    if isinstance(generation, int) and not isinstance(generation, bool)
                    else 0
                )
                state["stop_generation"] = current_generation + 1
                changed = True
            if changed:
                revision = state.get("state_revision", 1)
                current_revision = (
                    revision if isinstance(revision, int) and not isinstance(revision, bool) else 1
                )
                state["state_revision"] = current_revision + 1
            self._write_unlocked(state, faults)
            return state, faults

    def add_fault(self, failure: str) -> tuple[dict[str, JSONValue], set[str]]:
        with self._lock():
            state, faults = self._read_unlocked()
            faults.add(failure)
            self._write_unlocked(state, faults)
            return state, faults

    def consume_fault(self, failure: str) -> tuple[bool, dict[str, JSONValue], set[str]]:
        with self._lock():
            state, faults = self._read_unlocked()
            present = failure in faults
            faults.discard(failure)
            if present:
                self._write_unlocked(state, faults)
            return present, state, faults

    def _lock(self) -> TextIO:
        lock_file = self.lock_path.open("a+", encoding="utf-8")
        os.chmod(self.lock_path, 0o600)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        return lock_file

    def _read_unlocked(self) -> tuple[dict[str, JSONValue], set[str]]:
        if not self.path.exists():
            return _default_state(), set()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("persistent simulator state is unreadable") from error
        if not isinstance(raw, dict) or not isinstance(raw.get("state"), dict):
            raise RuntimeError("persistent simulator state has an invalid structure")
        raw_faults = raw.get("faults", [])
        if not isinstance(raw_faults, list) or not all(
            isinstance(item, str) for item in raw_faults
        ):
            raise RuntimeError("persistent simulator faults have an invalid structure")
        state = _default_state()
        state.update(cast(dict[str, JSONValue], raw["state"]))
        return state, set(raw_faults)

    def _write_unlocked(self, state: dict[str, JSONValue], faults: set[str]) -> None:
        payload = json.dumps(
            {"state": state, "faults": sorted(faults)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if temporary.exists():
                temporary.unlink()


class SimulatorAdapter:
    """A complete adapter with cancellable motion and an out-of-band stop path."""

    adapter_type = "simulator"

    def __init__(
        self,
        config: SimulatorConfig | None = None,
        *,
        initial_state: Mapping[str, JSONValue] | None = None,
    ) -> None:
        self.config = config or SimulatorConfig()
        self.device_id = self.config.device_id
        self._state: dict[str, JSONValue] = _default_state()
        if initial_state is not None:
            self._state.update(deepcopy(dict(initial_state)))
        revision = self._state.get("state_revision", 1)
        self._revision = (
            revision if isinstance(revision, int) and not isinstance(revision, bool) else 1
        )
        self._state["state_revision"] = self._revision
        self._state_lock = asyncio.Lock()
        self._active: dict[UUID, asyncio.Event] = {}
        self._active_lock = asyncio.Lock()
        self._faults: set[str] = set()
        self._persistent = (
            _PersistentState(self.config.state_path) if self.config.state_path is not None else None
        )

    async def connect(self) -> None:
        """Mark the simulated controller online."""

        snapshot = await self.snapshot()
        await self._update_state(
            online=True,
            controller_ready=snapshot.state.get("estop_latched") is not True,
        )

    async def disconnect(self) -> None:
        """Stop active work and mark the simulated controller offline."""

        await self.stop_all("adapter disconnect")
        if self._persistent is None:
            await self._update_state(online=False, controller_ready=False)
        else:
            async with self._state_lock:
                self._state.update(online=False, controller_ready=False)

    async def snapshot(self) -> DeviceSnapshot:
        """Return a deep copy so callers cannot mutate simulator state."""

        if self._persistent is not None:
            persisted_state, faults = await asyncio.to_thread(self._persistent.read)
            async with self._state_lock:
                self._state = persisted_state
                self._faults = faults
                self._revision = self._revision_from_state(persisted_state)
        async with self._state_lock:
            snapshot_state = cast(JSONMapping, deepcopy(self._state))
            revision = self._revision
        return DeviceSnapshot(self.device_id, snapshot_state, revision)

    async def execute(
        self,
        operation: BoundOperation,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
    ) -> ExecutionResult:
        """Execute one supported high-level operation within the context timeout."""

        started_at = utc_now()
        cancel_event = asyncio.Event()
        async with self._active_lock:
            self._active[context.action_id] = cancel_event
        try:
            async with asyncio.timeout(context.timeout_ms / 1000):
                result_data = await self._execute_operation(
                    operation.name, arguments, context, progress, cancel_event
                )
            return ExecutionResult(True, result_data, started_at=started_at, finished_at=utc_now())
        except TimeoutError:
            cancel_event.set()
            await self._finish_motion()
            return ExecutionResult(
                False,
                error_code=AdapterErrorCode.ADAPTER_TIMEOUT,
                error_message="simulator operation timed out",
                started_at=started_at,
                finished_at=utc_now(),
            )
        except _SimulatorFailure as exc:
            return ExecutionResult(
                False,
                error_code=exc.code,
                error_message=str(exc),
                started_at=started_at,
                finished_at=utc_now(),
            )
        except asyncio.CancelledError:
            cancel_event.set()
            await self._finish_motion()
            raise
        finally:
            async with self._active_lock:
                self._active.pop(context.action_id, None)

    async def _execute_operation(
        self,
        operation_name: str,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> JSONMapping:
        if await self._consume_fault("execution"):
            return await self._raise_execution_failure()
        if await self._consume_fault("timeout"):
            await asyncio.sleep((context.timeout_ms / 1000) + 1)

        snapshot = await self.snapshot()
        online = snapshot.state.get("online") is True
        if not online:
            raise _SimulatorFailure(AdapterErrorCode.DEVICE_OFFLINE, "simulator is offline")

        if operation_name == "get_state":
            return dict(snapshot.state)
        if operation_name == "read_distance":
            sensor = snapshot.state.get("distance_sensor")
            if not isinstance(sensor, Mapping) or sensor.get("healthy") is not True:
                raise _SimulatorFailure(
                    AdapterErrorCode.PRECONDITION_FAILED, "distance sensor is unhealthy"
                )
            return {"distance_m": sensor.get("distance_m")}
        if operation_name == "stop_all":
            result = await self.stop_all("bound stop operation")
            return {"stopped": result.success}
        if operation_name == "emergency_stop":
            result = await self.emergency_stop("bound emergency-stop operation")
            return {"stopped": result.success, "estop_latched": result.estop_latched}

        failure = self._state_change_failure(snapshot, motion=operation_name == "set_servo_angle")
        if failure is not None:
            raise failure
        if operation_name == "set_led":
            state = arguments.get("state")
            if not isinstance(state, bool):
                raise _SimulatorFailure(
                    AdapterErrorCode.INVALID_ARGUMENTS, "state must be a boolean"
                )
            await self._set_nested("led", "on", state)
            await progress(ProgressEvent(context.action_id, 1, 100.0, "LED state updated"))
            return {"on": state}
        if operation_name == "set_servo_angle":
            return await self._set_servo(arguments, context, progress, cancel_event)
        raise _SimulatorFailure(
            AdapterErrorCode.UNSUPPORTED_OPERATION,
            f"unsupported simulator operation: {operation_name}",
        )

    async def _set_servo(
        self,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
        cancel_event: asyncio.Event,
    ) -> JSONMapping:
        raw_angle = arguments.get("angle_deg")
        if isinstance(raw_angle, bool) or not isinstance(raw_angle, int | float):
            raise _SimulatorFailure(
                AdapterErrorCode.INVALID_ARGUMENTS, "angle_deg must be a number"
            )
        target = float(raw_angle)
        if not 0.0 <= target <= 180.0:
            raise _SimulatorFailure(
                AdapterErrorCode.INVALID_ARGUMENTS, "angle_deg must be between 0 and 180"
            )
        snapshot = await self.snapshot()
        servo = snapshot.state.get("servo")
        if not isinstance(servo, Mapping) or servo.get("healthy") is not True:
            raise _SimulatorFailure(AdapterErrorCode.PRECONDITION_FAILED, "servo is unhealthy")
        current_value = servo.get("angle_deg")
        if isinstance(current_value, bool) or not isinstance(current_value, int | float):
            current_value = 90.0
        start = float(current_value)
        generation_value = snapshot.state.get("stop_generation", 0)
        start_generation = (
            generation_value
            if isinstance(generation_value, int) and not isinstance(generation_value, bool)
            else 0
        )
        await self._update_state(motion_state="MOVING")
        try:
            for step in range(1, self.config.servo_steps + 1):
                if cancel_event.is_set():
                    raise _SimulatorFailure(
                        AdapterErrorCode.EXECUTION_CANCELLED, "servo motion was cancelled"
                    )
                await asyncio.sleep(self.config.step_delay_ms / 1000)
                if cancel_event.is_set():
                    raise _SimulatorFailure(
                        AdapterErrorCode.EXECUTION_CANCELLED, "servo motion was cancelled"
                    )
                current = await self.snapshot()
                if current.state.get("estop_latched") is True:
                    raise _SimulatorFailure(AdapterErrorCode.ESTOP_LATCHED, "E-Stop is latched")
                generation_value = current.state.get("stop_generation", 0)
                generation = (
                    generation_value
                    if isinstance(generation_value, int) and not isinstance(generation_value, bool)
                    else 0
                )
                if generation != start_generation:
                    raise _SimulatorFailure(
                        AdapterErrorCode.EXECUTION_CANCELLED,
                        "servo motion was stopped through the priority control path",
                    )
                angle = start + ((target - start) * step / self.config.servo_steps)
                await self._set_nested("servo", "angle_deg", round(angle, 4))
                await progress(
                    ProgressEvent(
                        context.action_id,
                        step,
                        step * 100.0 / self.config.servo_steps,
                        "Servo moving",
                        details={"angle_deg": round(angle, 4)},
                    )
                )
            return {"angle_deg": target}
        finally:
            await self._finish_motion()

    @staticmethod
    async def _raise_execution_failure() -> JSONMapping:
        raise _SimulatorFailure(AdapterErrorCode.EXECUTION_FAILED, "injected execution failure")

    @staticmethod
    def _state_change_failure(
        snapshot: DeviceSnapshot, *, motion: bool
    ) -> _SimulatorFailure | None:
        if snapshot.state.get("estop_latched") is True:
            return _SimulatorFailure(AdapterErrorCode.ESTOP_LATCHED, "E-Stop is latched")
        if snapshot.state.get("controller_ready") is not True:
            return _SimulatorFailure(
                AdapterErrorCode.PRECONDITION_FAILED, "controller is not ready"
            )
        if motion and snapshot.state.get("obstacle_clear") is not True:
            return _SimulatorFailure(
                AdapterErrorCode.PRECONDITION_FAILED, "obstacle clearance is false"
            )
        return None

    async def cancel(self, action_id: UUID, reason: str) -> CancellationResult:
        """Signal an active action without waiting for the device action lock."""

        del reason
        async with self._active_lock:
            event = self._active.get(action_id)
            if event is None:
                return CancellationResult(False, action_id, "action is not active")
            event.set()
        await self._finish_motion()
        return CancellationResult(True, action_id, "cancellation signalled")

    async def stop_all(self, reason: str) -> StopResult:
        """Immediately stop all simulated motion without latching E-Stop."""

        del reason
        async with self._active_lock:
            active = tuple(self._active)
            for event in self._active.values():
                event.set()
        snapshot = await self.snapshot()
        motion_state = "STOPPED" if snapshot.state.get("estop_latched") is True else "IDLE"
        await self._update_state(increment_stop=True, motion_state=motion_state)
        snapshot = await self.snapshot()
        return StopResult(
            True,
            snapshot.state.get("estop_latched") is True,
            active,
            "all simulator motion stopped",
        )

    async def emergency_stop(self, reason: str) -> StopResult:
        """Immediately stop work and latch the simulated E-Stop."""

        del reason
        async with self._active_lock:
            active = tuple(self._active)
            for event in self._active.values():
                event.set()
        await self._update_state(
            increment_stop=True,
            motion_state="STOPPED",
            estop_latched=True,
            controller_ready=False,
        )
        return StopResult(True, True, active, "simulator E-Stop latched")

    async def reset_estop(self, *, simulator_only: bool) -> None:
        """Development CLI hook; this method must never be exposed as an API/tool."""

        if self.config.environment != "development" or not simulator_only:
            raise PermissionError("simulator E-Stop reset requires development simulator CLI")
        await self._update_state(estop_latched=False, motion_state="IDLE", controller_ready=True)

    async def verify(
        self, verification: VerificationSpec, arguments: JSONMapping
    ) -> VerificationResult:
        """Verify state equality/tolerance using only trusted state paths."""

        if await self._consume_fault("verification"):
            return VerificationResult(False, message="injected verification failure")
        if verification.type is VerificationType.NONE:
            return VerificationResult(True, message="no verification required")
        if verification.state_path is None:
            return VerificationResult(False, message="verification state path is missing")
        snapshot = await self.snapshot()
        observed = _lookup_state(snapshot.state, verification.state_path)
        expected = verification.expected_value
        if verification.expected_from_argument is not None:
            expected = arguments.get(verification.expected_from_argument)
        if verification.type is VerificationType.STATE_EQUALS:
            success = observed == expected
        elif verification.type is VerificationType.STATE_TOLERANCE:
            success = _within_tolerance(observed, expected, verification.tolerance)
        else:
            success = False
        return VerificationResult(
            success,
            observed,
            expected,
            "verification succeeded" if success else "state did not match expected value",
        )

    async def inject_failure(self, failure: str) -> None:
        """Enable one-shot test/dev fault injection."""

        if self.config.environment != "development":
            raise PermissionError("fault injection is disabled outside development")
        if failure not in {"execution", "timeout", "verification"}:
            raise ValueError(f"unknown simulator fault: {failure}")
        if self._persistent is None:
            self._faults.add(failure)
            return
        state, faults = await asyncio.to_thread(self._persistent.add_fault, failure)
        async with self._state_lock:
            self._state = state
            self._faults = faults
            self._revision = self._revision_from_state(state)

    async def set_distance(self, distance_m: float) -> None:
        """Development fixture hook for distance telemetry."""

        if self.config.environment != "development":
            raise PermissionError("simulator mutation is disabled outside development")
        if distance_m < 0:
            raise ValueError("distance cannot be negative")
        await self._set_nested("distance_sensor", "distance_m", distance_m)

    async def set_obstacle(self, blocked: bool) -> None:
        """Development fixture hook for obstacle state."""

        if self.config.environment != "development":
            raise PermissionError("simulator mutation is disabled outside development")
        await self._update_state(obstacle_clear=not blocked)

    async def _finish_motion(self) -> None:
        snapshot = await self.snapshot()
        if snapshot.state.get("estop_latched") is True:
            await self._update_state(motion_state="STOPPED")
        else:
            await self._update_state(motion_state="IDLE")

    async def _set_nested(self, container: str, key: str, value: JSONValue) -> None:
        if self._persistent is not None:
            state, faults = await asyncio.to_thread(
                self._persistent.update,
                nested=(container, key, value),
            )
            async with self._state_lock:
                self._state = state
                self._faults = faults
                self._revision = self._revision_from_state(state)
            return
        async with self._state_lock:
            current = self._state.get(container)
            nested = dict(current) if isinstance(current, Mapping) else {}
            nested[key] = value
            self._state[container] = nested
            self._bump_revision_locked()

    async def _update_state(self, *, increment_stop: bool = False, **values: JSONValue) -> None:
        if self._persistent is not None:
            state, faults = await asyncio.to_thread(
                self._persistent.update,
                values=values,
                increment_stop=increment_stop,
            )
            async with self._state_lock:
                self._state = state
                self._faults = faults
                self._revision = self._revision_from_state(state)
            return
        async with self._state_lock:
            changed = any(self._state.get(key) != value for key, value in values.items())
            self._state.update(values)
            if increment_stop:
                generation = self._state.get("stop_generation", 0)
                current_generation = (
                    generation
                    if isinstance(generation, int) and not isinstance(generation, bool)
                    else 0
                )
                self._state["stop_generation"] = current_generation + 1
                changed = True
            if changed:
                self._bump_revision_locked()

    async def _consume_fault(self, failure: str) -> bool:
        if self.config.environment != "development":
            return False
        if self._persistent is None:
            if failure not in self._faults:
                return False
            self._faults.discard(failure)
            return True
        present, state, faults = await asyncio.to_thread(self._persistent.consume_fault, failure)
        async with self._state_lock:
            self._state = state
            self._faults = faults
            self._revision = self._revision_from_state(state)
        return present

    @staticmethod
    def _revision_from_state(state: Mapping[str, JSONValue]) -> int:
        revision = state.get("state_revision", 1)
        return revision if isinstance(revision, int) and not isinstance(revision, bool) else 1

    def _bump_revision_locked(self) -> None:
        self._revision += 1
        self._state["state_revision"] = self._revision


class _SimulatorFailure(RuntimeError):
    def __init__(self, code: AdapterErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def _lookup_state(state: JSONMapping, path: str) -> JSONValue:
    current: JSONValue = dict(state)
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _within_tolerance(observed: JSONValue, expected: JSONValue, tolerance: float) -> bool:
    if isinstance(observed, bool) or isinstance(expected, bool):
        return False
    if not isinstance(observed, int | float) or not isinstance(expected, int | float):
        return False
    return abs(float(observed) - float(expected)) <= tolerance
