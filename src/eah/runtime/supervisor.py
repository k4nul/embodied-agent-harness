"""Deterministic action execution, verification, cancellation, and stop priority."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from eah.adapters.base import (
    AdapterError,
    AdapterErrorCode,
    DeviceAdapter,
)
from eah.adapters.base import (
    BoundOperation as AdapterBoundOperation,
)
from eah.adapters.base import (
    DeviceSnapshot as AdapterSnapshot,
)
from eah.adapters.base import (
    ExecutionContext as AdapterExecutionContext,
)
from eah.adapters.base import (
    ExecutionResult as AdapterExecutionResult,
)
from eah.adapters.base import (
    ProgressEvent as AdapterProgressEvent,
)
from eah.adapters.base import (
    StopResult as AdapterStopResult,
)
from eah.adapters.base import (
    VerificationSpec as AdapterVerificationSpec,
)
from eah.adapters.base import (
    VerificationType as AdapterVerificationType,
)
from eah.capabilities.models import CapabilityManifest, DeviceCapabilityBinding
from eah.domain import (
    ActionRecord,
    ActionStateMachine,
    ActionStatus,
    DeviceSnapshot,
    ErrorCode,
    ExecutionResult,
    InvalidActionTransition,
    InvalidTransitionEvent,
    PolicyDecision,
    PolicyDecisionKind,
    VerificationResult,
    VerificationType,
)
from eah.runtime.events import EventBus

ActionUpdateHook = Callable[[ActionRecord], Awaitable[None]]
PreExecutionValidator = Callable[
    [ActionRecord, CapabilityManifest, DeviceSnapshot, bool, int | None],
    Awaitable[PolicyDecision],
]
InvalidTransitionHook = Callable[[ActionRecord, InvalidTransitionEvent], Awaitable[None]]


@dataclass(slots=True)
class ActiveExecution:
    """Bookkeeping for one device execution task."""

    action: ActionRecord
    adapter: DeviceAdapter
    task: asyncio.Task[AdapterExecutionResult]


def _domain_snapshot(snapshot: AdapterSnapshot) -> DeviceSnapshot:
    state = snapshot.state
    led = _mapping(state.get("led"))
    servo = _mapping(state.get("servo"))
    sensor = _mapping(state.get("distance_sensor"))
    return DeviceSnapshot(
        device_id=snapshot.device_id,
        online=state.get("online") is True,
        controller_ready=state.get("controller_ready") is True,
        estop_latched=state.get("estop_latched") is True,
        motion_state=str(state.get("motion_state", "UNKNOWN")),
        led={"on": led.get("on") is True},
        servo={
            "angle_deg": _safe_float(servo.get("angle_deg"), 90.0),
            "healthy": servo.get("healthy") is True,
        },
        distance_sensor={
            "distance_m": max(0.0, _safe_float(sensor.get("distance_m"), 0.0)),
            "healthy": sensor.get("healthy") is True,
        },
        obstacle_clear=state.get("obstacle_clear") is True,
        localization_valid=state.get("localization_valid", True) is True,
        state_revision=snapshot.state_revision,
        captured_at=snapshot.captured_at,
        adapter_data=dict(state),
    )


def _safe_float(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        return {}
    return cast(Mapping[str, object], value)


def _integer(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _error_code(code: AdapterErrorCode | None) -> ErrorCode:
    if code is None:
        return ErrorCode.EXECUTION_FAILED
    with suppress(ValueError):
        return ErrorCode(code.value)
    return ErrorCode.EXECUTION_FAILED


class ExecutionSupervisor:
    """Serializes normal actions per device while exposing out-of-band stop paths."""

    def __init__(
        self,
        adapters: Mapping[str, DeviceAdapter],
        event_bus: EventBus,
        *,
        operation_adapters: Mapping[tuple[str, str], DeviceAdapter] | None = None,
        action_update_hook: ActionUpdateHook | None = None,
        pre_execution_validator: PreExecutionValidator | None = None,
        invalid_transition_hook: InvalidTransitionHook | None = None,
    ) -> None:
        self._adapters = dict(adapters)
        self._operation_adapters = dict(operation_adapters or {})
        self._events = event_bus
        self._update_hook = action_update_hook
        self._pre_execution_validator = pre_execution_validator
        self._invalid_transition_hook = invalid_transition_hook
        self._state_machine = ActionStateMachine()
        self._device_locks = {device_id: asyncio.Lock() for device_id in adapters}
        self._active: dict[UUID, ActiveExecution] = {}
        self._active_lock = asyncio.Lock()
        self._cancelled_before_start: set[UUID] = set()
        self._accepting = True

    @property
    def accepting(self) -> bool:
        return self._accepting

    async def active_action_ids(self, device_id: str) -> list[UUID]:
        """Return active execution IDs for deterministic policy evaluation."""

        async with self._active_lock:
            return [
                action_id
                for action_id, execution in self._active.items()
                if execution.action.device_id == device_id
            ]

    async def connect(self) -> None:
        """Connect all configured adapters before readiness is reported."""

        unique = {id(adapter): adapter for adapter in self._adapters.values()}
        unique.update({id(adapter): adapter for adapter in self._operation_adapters.values()})
        await asyncio.gather(*(adapter.connect() for adapter in unique.values()))
        for device_id in self._adapters:
            await self._events.publish(
                "adapter.connection_changed", {"connected": True}, device_id=device_id
            )

    async def snapshot(self, device_id: str) -> DeviceSnapshot:
        """Return a normalized snapshot from the configured adapter."""

        return _domain_snapshot(await self._adapter(device_id).snapshot())

    async def execute(
        self,
        action: ActionRecord,
        capability: CapabilityManifest,
        binding: DeviceCapabilityBinding,
        *,
        confirmation_validated: bool = False,
        policy_revalidated: bool = False,
        expected_state_revision: int | None = None,
    ) -> ExecutionResult:
        """Queue, execute, and verify one already policy-approved action."""

        if not self._accepting:
            return await self._fail(action, ErrorCode.DEVICE_BUSY, "gateway is shutting down")
        if (
            capability.capability_id != action.capability_id
            or binding.capability_id != action.capability_id
        ):
            return await self._fail(
                action,
                ErrorCode.INVALID_ARGUMENTS,
                "action, capability, and trusted binding do not match",
            )
        adapter = self._operation_adapter(action.device_id, binding)
        confirmation_satisfied = (
            action.status is ActionStatus.AWAITING_CONFIRMATION
            and confirmation_validated
            and policy_revalidated
        )
        if action.status is ActionStatus.VALIDATING:
            await self._transition(action, ActionStatus.QUEUED)
        elif action.status is ActionStatus.AWAITING_CONFIRMATION:
            await self._transition(
                action,
                ActionStatus.QUEUED,
                confirmation_validated=confirmation_validated,
                policy_revalidated=policy_revalidated,
            )
        await self._changed(action)
        lock = self._device_locks[action.device_id]
        async with lock:
            if action.action_id in self._cancelled_before_start:
                self._cancelled_before_start.discard(action.action_id)
                if action.status is not ActionStatus.CANCELLING:
                    await self._transition(action, ActionStatus.CANCELLING)
                await self._transition(action, ActionStatus.CANCELLED)
                await self._changed(action)
                return ExecutionResult(
                    success=False,
                    error_code=ErrorCode.EXECUTION_CANCELLED,
                    error_message="action cancelled before execution",
                    cancelled=True,
                )
            snapshot = await self.snapshot(action.device_id)
            action.state_revision_before = snapshot.state_revision
            if self._pre_execution_validator is not None:
                try:
                    decision = await self._pre_execution_validator(
                        action,
                        capability,
                        snapshot,
                        confirmation_satisfied,
                        expected_state_revision,
                    )
                except Exception:
                    return await self._fail(
                        action,
                        ErrorCode.POLICY_DENIED,
                        "pre-execution policy validation was unavailable",
                    )
                action.policy_decision = decision
                await self._events.publish(
                    "policy.decision",
                    {"phase": "pre_execution", **decision.model_dump(mode="json")},
                    request_id=action.request_id,
                    action_id=action.action_id,
                    device_id=action.device_id,
                )
                if decision.decision is not PolicyDecisionKind.ALLOW:
                    return await self._fail(
                        action,
                        ErrorCode.POLICY_DENIED,
                        decision.human_readable_reason,
                    )
            await self._transition(action, ActionStatus.EXECUTING)
            await self._changed(action)
            await self._events.publish(
                "execution.started",
                {"capability_id": action.capability_id},
                request_id=action.request_id,
                action_id=action.action_id,
                device_id=action.device_id,
            )
            operation = self._bound_operation(capability, binding)
            context = AdapterExecutionContext(
                action_id=action.action_id,
                request_id=action.request_id,
                timeout_ms=capability.spec.execution.timeout_ms,
            )

            async def progress(event: AdapterProgressEvent) -> None:
                await self._events.publish(
                    "action.progress",
                    {
                        "sequence": event.sequence,
                        "percent": event.percent,
                        "message": event.message,
                        "details": dict(event.details),
                    },
                    request_id=action.request_id,
                    action_id=action.action_id,
                    device_id=action.device_id,
                )

            task = asyncio.create_task(
                self._execute_adapter(
                    adapter, operation, action.validated_arguments, context, progress
                )
            )
            async with self._active_lock:
                self._active[action.action_id] = ActiveExecution(action, adapter, task)
            try:
                result = await task
            finally:
                async with self._active_lock:
                    self._active.pop(action.action_id, None)

            if action.status in {ActionStatus.ABORTING, ActionStatus.ABORTED}:
                if action.status is ActionStatus.ABORTING:
                    await self._transition(action, ActionStatus.ABORTED)
                await self._changed(action)
                return ExecutionResult(
                    success=False,
                    error_code=ErrorCode.EXECUTION_CANCELLED,
                    error_message="action aborted by safety stop",
                    cancelled=True,
                )
            if action.status is ActionStatus.CANCELLING:
                await self._transition(action, ActionStatus.CANCELLED)
                await self._changed(action)
                return ExecutionResult(
                    success=False,
                    error_code=ErrorCode.EXECUTION_CANCELLED,
                    error_message="action cancelled",
                    cancelled=True,
                )
            if not result.success:
                if result.error_code is AdapterErrorCode.EXECUTION_CANCELLED:
                    return await self._interrupt(action, result, emergency=False)
                if result.error_code is AdapterErrorCode.ESTOP_LATCHED:
                    return await self._interrupt(action, result, emergency=True)
                return await self._fail(
                    action,
                    _error_code(result.error_code),
                    result.error_message or "adapter execution failed",
                    result=result,
                )
            verification_required = capability.spec.verification.type is not VerificationType.NONE
            verification: VerificationResult | None = None
            if verification_required:
                await self._transition(action, ActionStatus.VERIFYING)
                await self._changed(action)
                adapter_verification = await adapter.verify(
                    self._verification_spec(capability), action.validated_arguments
                )
                verification = VerificationResult(
                    success=adapter_verification.success,
                    verification_type=capability.spec.verification.type,
                    expected=adapter_verification.expected,
                    actual=adapter_verification.observed,
                    message=adapter_verification.message,
                )
                action.verification_result = verification
                if not verification.success:
                    return await self._fail(
                        action,
                        ErrorCode.VERIFICATION_FAILED,
                        verification.message or "post-execution verification failed",
                        result=result,
                    )
            after = await self.snapshot(action.device_id)
            action.state_revision_after = after.state_revision
            await self._transition(
                action,
                ActionStatus.SUCCEEDED,
                verification_required=verification_required,
            )
            await self._changed(action)
            normalized = self._execution_result(result)
            await self._events.publish(
                "execution.completed",
                {"result": normalized.model_dump(mode="json")},
                request_id=action.request_id,
                action_id=action.action_id,
                device_id=action.device_id,
            )
            return normalized

    async def cancel(self, action: ActionRecord, reason: str) -> bool:
        """Prioritize cancellation over work queued behind the device lock."""

        if action.status.terminal:
            return False
        was_queued = action.status is ActionStatus.QUEUED
        if action.status is not ActionStatus.CANCELLING:
            await self._transition(action, ActionStatus.CANCELLING)
            await self._changed(action)
        async with self._active_lock:
            active = self._active.get(action.action_id)
        if active is None:
            if was_queued:
                self._cancelled_before_start.add(action.action_id)
            else:
                await self._transition(action, ActionStatus.CANCELLED)
                await self._changed(action)
            return True
        result = await active.adapter.cancel(action.action_id, reason)
        if result.accepted:
            active.task.cancel()
        return result.accepted

    async def stop_all(self, device_id: str, reason: str = "local stop") -> AdapterStopResult:
        """Use the adapter high-priority path without acquiring the action lock."""

        adapter = self._adapter(device_id)
        result = await adapter.stop_all(reason)
        await self._stop_secondary_adapters(device_id, reason, emergency=False)
        await self._abort_active(device_id, emergency=False)
        await self._events.publish("safety.stop", {"reason": reason}, device_id=device_id)
        return result

    async def emergency_stop(
        self, device_id: str, reason: str = "local emergency stop"
    ) -> AdapterStopResult:
        """Latch E-Stop through a path independent of planner, policy, and normal locks."""

        adapter = self._adapter(device_id)
        result = await adapter.emergency_stop(reason)
        await self._stop_secondary_adapters(device_id, reason, emergency=True)
        await self._abort_active(device_id, emergency=True)
        await self._events.publish(
            "safety.emergency_stop",
            {"reason": reason, "estop_latched": result.estop_latched},
            device_id=device_id,
        )
        return result

    async def shutdown(self, timeout_seconds: float) -> None:
        """Stop accepting work, cancel actions, stop devices, and disconnect boundedly."""

        self._accepting = False
        async with self._active_lock:
            active = tuple(self._active.values())
        for execution in active:
            await execution.adapter.cancel(execution.action.action_id, "gateway shutdown")
            execution.task.cancel()

        async def close_adapter(device_id: str, adapter: DeviceAdapter) -> None:
            with suppress(RuntimeError, OSError, TimeoutError):
                await adapter.stop_all("gateway shutdown")
            await adapter.disconnect()
            await self._events.publish(
                "adapter.connection_changed", {"connected": False}, device_id=device_id
            )

        all_adapters: dict[tuple[str, int], DeviceAdapter] = {
            (device_id, id(adapter)): adapter for device_id, adapter in self._adapters.items()
        }
        all_adapters.update(
            {
                (device_id, id(adapter)): adapter
                for (device_id, _), adapter in self._operation_adapters.items()
            }
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                await asyncio.gather(
                    *(
                        close_adapter(device_id, adapter)
                        for (device_id, _), adapter in all_adapters.items()
                    )
                )
        except TimeoutError:
            for execution in active:
                execution.task.cancel()

    async def _execute_adapter(
        self,
        adapter: DeviceAdapter,
        operation: AdapterBoundOperation,
        arguments: Mapping[str, Any],
        context: AdapterExecutionContext,
        progress: Callable[[AdapterProgressEvent], Awaitable[None]],
    ) -> AdapterExecutionResult:
        try:
            async with asyncio.timeout(context.timeout_ms / 1000):
                return await adapter.execute(operation, arguments, context, progress)
        except AdapterError as error:
            return AdapterExecutionResult(False, error_code=error.code, error_message=str(error))
        except TimeoutError:
            return AdapterExecutionResult(
                False,
                error_code=AdapterErrorCode.ADAPTER_TIMEOUT,
                error_message="execution supervisor timeout",
            )
        except asyncio.CancelledError:
            return AdapterExecutionResult(
                False,
                error_code=AdapterErrorCode.EXECUTION_CANCELLED,
                error_message="execution task cancelled",
            )
        except RuntimeError as error:
            code = getattr(error, "code", AdapterErrorCode.EXECUTION_FAILED)
            if not isinstance(code, AdapterErrorCode):
                code = AdapterErrorCode.EXECUTION_FAILED
            return AdapterExecutionResult(False, error_code=code, error_message=str(error))

    async def _abort_active(self, device_id: str, *, emergency: bool) -> None:
        async with self._active_lock:
            executions = tuple(
                execution
                for execution in self._active.values()
                if execution.action.device_id == device_id
            )
        for execution in executions:
            action = execution.action
            if not action.status.terminal and action.status is not ActionStatus.ABORTING:
                await self._transition(action, ActionStatus.ABORTING)
                await self._changed(action)
            execution.task.cancel()
            if action.status is ActionStatus.ABORTING:
                await self._transition(action, ActionStatus.ABORTED)
                action.error_code = (
                    ErrorCode.ESTOP_LATCHED if emergency else ErrorCode.EXECUTION_CANCELLED
                )
                action.error_message = "emergency stop" if emergency else "stop requested"
                await self._changed(action)

    async def _fail(
        self,
        action: ActionRecord,
        code: ErrorCode,
        message: str,
        *,
        result: AdapterExecutionResult | None = None,
    ) -> ExecutionResult:
        action.error_code = code
        action.error_message = message
        if not action.status.terminal:
            await self._transition(action, ActionStatus.FAILED)
        await self._changed(action)
        normalized = ExecutionResult(
            success=False,
            result=dict(result.data) if result is not None else {},
            error_code=code,
            error_message=message,
            duration_ms=result.duration_ms if result is not None else 0,
            timed_out=code is ErrorCode.ADAPTER_TIMEOUT,
            cancelled=code is ErrorCode.EXECUTION_CANCELLED,
            truncated=(bool(result.data.get("truncated", False)) if result is not None else False),
        )
        await self._events.publish(
            "execution.failed",
            {"error_code": code.value, "message": message},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        return normalized

    async def _interrupt(
        self,
        action: ActionRecord,
        result: AdapterExecutionResult,
        *,
        emergency: bool,
    ) -> ExecutionResult:
        intermediate = ActionStatus.ABORTING if emergency else ActionStatus.CANCELLING
        terminal = ActionStatus.ABORTED if emergency else ActionStatus.CANCELLED
        await self._transition(action, intermediate)
        await self._changed(action)
        await self._transition(action, terminal)
        action.error_code = ErrorCode.ESTOP_LATCHED if emergency else ErrorCode.EXECUTION_CANCELLED
        action.error_message = result.error_message
        await self._changed(action)
        normalized = self._execution_result(result)
        await self._events.publish(
            "execution.failed",
            {
                "error_code": action.error_code.value,
                "message": action.error_message or "execution interrupted",
            },
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        return normalized

    async def _transition(
        self,
        action: ActionRecord,
        target: ActionStatus,
        *,
        confirmation_validated: bool = False,
        policy_revalidated: bool = False,
        verification_required: bool = False,
    ) -> ActionRecord:
        try:
            return self._state_machine.transition(
                action,
                target,
                confirmation_validated=confirmation_validated,
                policy_revalidated=policy_revalidated,
                verification_required=verification_required,
            )
        except InvalidActionTransition as error:
            if self._invalid_transition_hook is not None:
                await self._invalid_transition_hook(action, error.event)
            raise

    async def _changed(self, action: ActionRecord) -> None:
        if self._update_hook is not None:
            await self._update_hook(action)
        await self._events.publish(
            "action.status_changed",
            {"status": action.status.value},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

    def _adapter(self, device_id: str) -> DeviceAdapter:
        try:
            return self._adapters[device_id]
        except KeyError as error:
            raise KeyError(f"unknown device: {device_id}") from error

    def _operation_adapter(self, device_id: str, binding: DeviceCapabilityBinding) -> DeviceAdapter:
        configured = binding.binding.get("adapterType")
        if isinstance(configured, str):
            adapter = self._operation_adapters.get((device_id, configured))
            if adapter is not None:
                return adapter
        return self._adapter(device_id)

    async def _stop_secondary_adapters(
        self, device_id: str, reason: str, *, emergency: bool
    ) -> None:
        primary = self._adapter(device_id)
        secondary = {
            id(adapter): adapter
            for (candidate_device, _), adapter in self._operation_adapters.items()
            if candidate_device == device_id and adapter is not primary
        }
        if emergency:
            await asyncio.gather(
                *(adapter.emergency_stop(reason) for adapter in secondary.values())
            )
        else:
            await asyncio.gather(*(adapter.stop_all(reason) for adapter in secondary.values()))

    @staticmethod
    def _bound_operation(
        capability: CapabilityManifest, binding: DeviceCapabilityBinding
    ) -> AdapterBoundOperation:
        operation = binding.binding.get("operation", binding.binding.get("type"))
        if not isinstance(operation, str):
            raise ValueError("trusted device binding has no operation")
        adapter_type = binding.binding.get("adapterType", "simulator")
        operation_name = operation
        if adapter_type == "process" and operation == "run_task":
            task_id = binding.binding.get("taskId")
            if not isinstance(task_id, str):
                raise ValueError("trusted process binding has no taskId")
            operation_name = task_id
        return AdapterBoundOperation(
            name=operation_name,
            adapter_type=str(adapter_type),
            configuration={},
            idempotent=capability.spec.execution.idempotent,
        )

    @staticmethod
    def _verification_spec(capability: CapabilityManifest) -> AdapterVerificationSpec:
        source = capability.spec.verification
        return AdapterVerificationSpec(
            type=AdapterVerificationType(source.type.value),
            state_path=source.state_path,
            expected_from_argument=source.expected_from_argument,
            expected_value=source.expected_value,
            tolerance=source.tolerance or 0.0,
        )

    @staticmethod
    def _execution_result(result: AdapterExecutionResult) -> ExecutionResult:
        data = dict(result.data)
        return ExecutionResult(
            success=result.success,
            result=data,
            error_code=None if result.success else _error_code(result.error_code),
            error_message=result.error_message,
            duration_ms=result.duration_ms,
            timed_out=result.error_code is AdapterErrorCode.ADAPTER_TIMEOUT,
            cancelled=result.error_code is AdapterErrorCode.EXECUTION_CANCELLED,
            truncated=bool(data.get("truncated", False)),
            stdout=str(data["stdout"]) if "stdout" in data else None,
            stderr=str(data["stderr"]) if "stderr" in data else None,
            exit_code=_integer(data.get("exit_code")),
        )
