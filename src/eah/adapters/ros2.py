"""Optional ROS 2 adapter with a transport seam for environments without ``rclpy``."""

from __future__ import annotations

import asyncio
import importlib
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, cast
from uuid import UUID

from eah.adapters.base import (
    AdapterError,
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

RosFeedbackCallback = Callable[[JSONMapping], Awaitable[None]]


class RosBindingType(StrEnum):
    """Supported trusted device-binding mechanisms."""

    SERVICE = "ros2_service"
    ACTION = "ros2_action"
    TOPIC_PUBLISH = "ros2_topic_publish"


@dataclass(frozen=True, slots=True)
class RosActionOutcome:
    """Normalized transport-level action outcome."""

    accepted: bool
    result: JSONMapping = field(default_factory=dict)


class Ros2Transport(Protocol):
    """Async ROS operations used by :class:`Ros2Adapter`."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def call_service(
        self, endpoint: str, interface: str, request: JSONMapping, timeout_s: float
    ) -> JSONMapping: ...

    async def send_action(
        self,
        action_id: UUID,
        endpoint: str,
        interface: str,
        goal: JSONMapping,
        feedback: RosFeedbackCallback,
        timeout_s: float,
    ) -> RosActionOutcome: ...

    async def cancel_action(self, action_id: UUID) -> bool: ...

    async def publish(self, endpoint: str, interface: str, message: JSONMapping) -> None: ...


@dataclass(frozen=True, slots=True)
class Ros2AdapterConfig:
    device_id: str
    node_name: str = "embodied_agent_harness"
    default_timeout_ms: int = 10_000

    def __post_init__(self) -> None:
        if not self.device_id or not self.node_name:
            raise ValueError("ROS 2 device and node names cannot be empty")
        if self.default_timeout_ms <= 0:
            raise ValueError("ROS 2 timeout must be positive")


class Ros2Adapter:
    """Translate trusted high-level bindings to an asynchronous ROS transport."""

    adapter_type = "ros2"

    def __init__(
        self,
        transport: Ros2Transport,
        config: Ros2AdapterConfig,
        *,
        stop_binding: JSONMapping | None = None,
    ) -> None:
        self.transport = transport
        self.config = config
        self.device_id = config.device_id
        self._stop_binding = dict(stop_binding or {})
        self._connected = False
        self._estop_latched = False
        self._active_actions: set[UUID] = set()
        self._active_lock = asyncio.Lock()
        self._state: dict[str, JSONValue] = {
            "online": False,
            "controller_ready": False,
            "estop_latched": False,
        }
        self._state_revision = 0
        self._state_lock = asyncio.Lock()

    async def connect(self) -> None:
        await self.transport.connect()
        self._connected = True
        await self._update_state(online=True, controller_ready=True)

    async def disconnect(self) -> None:
        await self.stop_all("ROS 2 adapter disconnect")
        await self.transport.disconnect()
        self._connected = False
        await self._update_state(online=False, controller_ready=False)

    async def snapshot(self) -> DeviceSnapshot:
        async with self._state_lock:
            state = cast(JSONMapping, _copy_json(self._state))
            revision = self._state_revision
        return DeviceSnapshot(self.device_id, state, revision)

    async def execute(
        self,
        operation: BoundOperation,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
    ) -> ExecutionResult:
        started_at = utc_now()
        if not self._connected:
            return _failure(AdapterErrorCode.DEVICE_OFFLINE, "ROS 2 adapter is offline", started_at)
        if self._estop_latched and operation.name not in {
            "get_state",
            "read_distance",
            "stop_all",
        }:
            return _failure(AdapterErrorCode.ESTOP_LATCHED, "ROS 2 E-Stop is latched", started_at)
        binding = _binding(operation.configuration)
        try:
            binding_type = RosBindingType(_required_string(binding, "type"))
            endpoint = _required_string(binding, "endpoint")
            interface = _required_string(binding, "interface")
            timeout_s = min(context.timeout_ms, self.config.default_timeout_ms) / 1000
            if binding_type is RosBindingType.SERVICE:
                request = _mapped_message(
                    arguments, binding.get("argumentMapping"), prefix="request"
                )
                result = await self.transport.call_service(endpoint, interface, request, timeout_s)
                if operation.name == "get_state":
                    await self._merge_state(result)
            elif binding_type is RosBindingType.ACTION:
                goal = _mapped_message(arguments, binding.get("argumentMapping"), prefix="goal")
                sequence = 0

                async def on_feedback(feedback_data: JSONMapping) -> None:
                    nonlocal sequence
                    sequence += 1
                    percent_value = feedback_data.get("percent")
                    percent = (
                        float(percent_value)
                        if isinstance(percent_value, int | float)
                        and not isinstance(percent_value, bool)
                        else None
                    )
                    await progress(
                        ProgressEvent(
                            context.action_id,
                            sequence,
                            percent,
                            "ROS 2 action feedback",
                            details=feedback_data,
                        )
                    )

                async with self._active_lock:
                    self._active_actions.add(context.action_id)
                try:
                    outcome = await self.transport.send_action(
                        context.action_id,
                        endpoint,
                        interface,
                        goal,
                        on_feedback,
                        timeout_s,
                    )
                finally:
                    async with self._active_lock:
                        self._active_actions.discard(context.action_id)
                if not outcome.accepted:
                    return _failure(
                        AdapterErrorCode.ROS_GOAL_REJECTED,
                        "ROS 2 action goal was rejected",
                        started_at,
                    )
                result = outcome.result
            else:
                static_message = binding.get("staticMessage")
                if not isinstance(static_message, Mapping):
                    static_message = {}
                message = cast(dict[str, JSONValue], _copy_json(dict(static_message)))
                mapped = _mapped_message(
                    arguments, binding.get("argumentMapping"), prefix="message"
                )
                _deep_merge(message, mapped)
                await self.transport.publish(endpoint, interface, message)
                result = {"published": True}
        except TimeoutError:
            return _failure(
                AdapterErrorCode.ADAPTER_TIMEOUT, "ROS 2 operation timed out", started_at
            )
        except AdapterError as exc:
            return _failure(exc.code, str(exc), started_at)
        except (KeyError, TypeError, ValueError) as exc:
            return _failure(AdapterErrorCode.INVALID_ARGUMENTS, str(exc), started_at)
        return ExecutionResult(True, result, started_at=started_at, finished_at=utc_now())

    async def cancel(self, action_id: UUID, reason: str) -> CancellationResult:
        del reason
        async with self._active_lock:
            active = action_id in self._active_actions
        if not active:
            return CancellationResult(False, action_id, "ROS 2 action is not active")
        cancelled = await self.transport.cancel_action(action_id)
        await self._run_stop_binding()
        return CancellationResult(cancelled, action_id, "ROS 2 goal cancellation requested")

    async def stop_all(self, reason: str) -> StopResult:
        del reason
        async with self._active_lock:
            active = tuple(self._active_actions)
        cancellations = await asyncio.gather(
            *(self.transport.cancel_action(action_id) for action_id in active)
        )
        stop_sent = await self._run_stop_binding()
        success = stop_sent and all(cancellations)
        return StopResult(success, self._estop_latched, active, "ROS 2 goals stopped")

    async def emergency_stop(self, reason: str) -> StopResult:
        result = await self.stop_all(reason)
        self._estop_latched = True
        await self._update_state(estop_latched=True)
        return StopResult(
            result.success,
            True,
            result.stopped_action_ids,
            "ROS 2 E-Stop latched; hardware controller remains authoritative",
        )

    async def _run_stop_binding(self) -> bool:
        if not self._stop_binding:
            return False
        try:
            binding_type = RosBindingType(_required_string(self._stop_binding, "type"))
            endpoint = _required_string(self._stop_binding, "endpoint")
            interface = _required_string(self._stop_binding, "interface")
            if binding_type is RosBindingType.TOPIC_PUBLISH:
                static_message = self._stop_binding.get("staticMessage")
                if not isinstance(static_message, Mapping):
                    raise AdapterError(
                        AdapterErrorCode.INVALID_ARGUMENTS,
                        "ROS 2 stop topic requires a staticMessage",
                    )
                await self.transport.publish(endpoint, interface, static_message)
                return True
            if binding_type is RosBindingType.SERVICE:
                await self.transport.call_service(endpoint, interface, {}, 1.0)
                return True
        except (AdapterError, TimeoutError, ValueError):
            return False
        return False

    async def verify(
        self, verification: VerificationSpec, arguments: JSONMapping
    ) -> VerificationResult:
        if verification.type is VerificationType.NONE:
            return VerificationResult(True, message="no verification required")
        if verification.state_path is None:
            return VerificationResult(False, message="verification state path is missing")
        observed = _lookup((await self.snapshot()).state, verification.state_path)
        expected = verification.expected_value
        if verification.expected_from_argument is not None:
            expected = arguments.get(verification.expected_from_argument)
        if verification.type is VerificationType.STATE_EQUALS:
            success = observed == expected
        elif verification.type is VerificationType.STATE_TOLERANCE:
            success = _numeric_match(observed, expected, verification.tolerance)
        else:
            success = False
        return VerificationResult(success, observed, expected, "ROS 2 state verification")

    async def _merge_state(self, state: JSONMapping) -> None:
        async with self._state_lock:
            self._state.update(cast(dict[str, JSONValue], _copy_json(dict(state))))
            self._state["online"] = True
            self._state["estop_latched"] = self._estop_latched
            self._state_revision += 1

    async def _update_state(self, **values: JSONValue) -> None:
        async with self._state_lock:
            if any(self._state.get(key) != value for key, value in values.items()):
                self._state.update(values)
                self._state_revision += 1


class FakeRos2Transport:
    """Deterministic fake covering service, action, cancellation, stop, and shutdown."""

    def __init__(self) -> None:
        self.connected = False
        self.service_results: dict[str, JSONMapping] = {}
        self.action_results: dict[str, RosActionOutcome] = {}
        self.action_feedback: dict[str, list[JSONMapping]] = {}
        self.action_delay_ms = 0
        self.published: list[tuple[str, str, JSONMapping]] = []
        self.service_calls: list[tuple[str, str, JSONMapping]] = []
        self._cancel_events: dict[UUID, asyncio.Event] = {}
        self.action_started = asyncio.Event()

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False
        for event in self._cancel_events.values():
            event.set()
        self._cancel_events.clear()

    async def call_service(
        self, endpoint: str, interface: str, request: JSONMapping, timeout_s: float
    ) -> JSONMapping:
        del timeout_s
        if not self.connected:
            raise AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "fake ROS 2 is disconnected")
        self.service_calls.append((endpoint, interface, request))
        return self.service_results.get(endpoint, {"success": True})

    async def send_action(
        self,
        action_id: UUID,
        endpoint: str,
        interface: str,
        goal: JSONMapping,
        feedback: RosFeedbackCallback,
        timeout_s: float,
    ) -> RosActionOutcome:
        del interface, goal
        if not self.connected:
            raise AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "fake ROS 2 is disconnected")
        cancel_event = asyncio.Event()
        self._cancel_events[action_id] = cancel_event
        self.action_started.set()
        try:
            async with asyncio.timeout(timeout_s):
                for item in self.action_feedback.get(endpoint, []):
                    if cancel_event.is_set():
                        raise AdapterError(
                            AdapterErrorCode.EXECUTION_CANCELLED, "fake ROS goal cancelled"
                        )
                    if self.action_delay_ms:
                        await asyncio.sleep(self.action_delay_ms / 1000)
                    await feedback(item)
                if self.action_delay_ms:
                    await asyncio.sleep(self.action_delay_ms / 1000)
                if cancel_event.is_set():
                    raise AdapterError(
                        AdapterErrorCode.EXECUTION_CANCELLED, "fake ROS goal cancelled"
                    )
                return self.action_results.get(endpoint, RosActionOutcome(True, {"success": True}))
        finally:
            self._cancel_events.pop(action_id, None)

    async def cancel_action(self, action_id: UUID) -> bool:
        event = self._cancel_events.get(action_id)
        if event is None:
            return False
        event.set()
        return True

    async def publish(self, endpoint: str, interface: str, message: JSONMapping) -> None:
        if not self.connected:
            raise AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "fake ROS 2 is disconnected")
        self.published.append((endpoint, interface, message))


class RclpyTransport:  # pragma: no cover - exercised only in a real optional ROS 2 runtime
    """Lazy dynamic ``rclpy`` bridge with a background multi-threaded executor."""

    def __init__(self, node_name: str = "embodied_agent_harness") -> None:
        self.node_name = node_name
        self._rclpy: Any = None
        self._node: Any = None
        self._executor: Any = None
        self._executor_thread: threading.Thread | None = None
        self._owns_context = False
        self._action_handles: dict[UUID, Any] = {}
        self._publishers: dict[tuple[str, str], Any] = {}

    async def connect(self) -> None:
        try:
            rclpy = importlib.import_module("rclpy")
            node_module = importlib.import_module("rclpy.node")
            executor_module = importlib.import_module("rclpy.executors")
        except ImportError as exc:
            raise AdapterError(
                AdapterErrorCode.DEPENDENCY_UNAVAILABLE,
                "rclpy is unavailable; install ROS 2 before enabling this adapter",
            ) from exc
        self._rclpy = rclpy
        if not rclpy.ok():
            rclpy.init(args=None)
            self._owns_context = True
        self._node = node_module.Node(self.node_name)
        self._executor = executor_module.MultiThreadedExecutor()
        self._executor.add_node(self._node)
        self._executor_thread = threading.Thread(
            target=self._executor.spin,
            name=f"{self.node_name}-executor",
            daemon=True,
        )
        self._executor_thread.start()

    async def disconnect(self) -> None:
        for action_id in tuple(self._action_handles):
            await self.cancel_action(action_id)
        if self._executor is not None:
            await asyncio.to_thread(self._executor.shutdown, timeout_sec=1.0)
        if self._executor_thread is not None:
            await asyncio.to_thread(self._executor_thread.join, 1.0)
        if self._node is not None:
            self._node.destroy_node()
        if self._owns_context and self._rclpy is not None and self._rclpy.ok():
            self._rclpy.shutdown()
        self._node = None
        self._executor = None
        self._executor_thread = None

    async def call_service(
        self, endpoint: str, interface: str, request: JSONMapping, timeout_s: float
    ) -> JSONMapping:
        node = self._require_node()
        service_type = _ros_interface("get_service", interface)
        client = node.create_client(service_type, endpoint)
        available = await asyncio.to_thread(client.wait_for_service, timeout_sec=timeout_s)
        if not available:
            node.destroy_client(client)
            raise TimeoutError("ROS 2 service unavailable")
        request_message = service_type.Request()
        _assign_ros_message(request_message, request)
        try:
            response = await _await_ros_future(client.call_async(request_message), timeout_s)
            return _ros_message_mapping(response)
        finally:
            node.destroy_client(client)

    async def send_action(
        self,
        action_id: UUID,
        endpoint: str,
        interface: str,
        goal: JSONMapping,
        feedback: RosFeedbackCallback,
        timeout_s: float,
    ) -> RosActionOutcome:
        node = self._require_node()
        action_module = importlib.import_module("rclpy.action")
        action_type = _ros_interface("get_action", interface)
        client = action_module.ActionClient(node, action_type, endpoint)
        available = await asyncio.to_thread(client.wait_for_server, timeout_sec=timeout_s)
        if not available:
            client.destroy()
            raise TimeoutError("ROS 2 action unavailable")
        goal_message = action_type.Goal()
        _assign_ros_message(goal_message, goal)
        event_loop = asyncio.get_running_loop()

        def feedback_callback(message: Any) -> None:
            data = _ros_message_mapping(message.feedback)

            async def deliver_feedback() -> None:
                await feedback(data)

            asyncio.run_coroutine_threadsafe(deliver_feedback(), event_loop)

        goal_handle = await _await_ros_future(
            client.send_goal_async(goal_message, feedback_callback=feedback_callback), timeout_s
        )
        if not goal_handle.accepted:
            client.destroy()
            return RosActionOutcome(False)
        self._action_handles[action_id] = goal_handle
        try:
            try:
                wrapped_result = await _await_ros_future(goal_handle.get_result_async(), timeout_s)
            except TimeoutError:
                await _await_ros_future(goal_handle.cancel_goal_async(), 1.0)
                raise
            return RosActionOutcome(True, _ros_message_mapping(wrapped_result.result))
        finally:
            self._action_handles.pop(action_id, None)
            client.destroy()

    async def cancel_action(self, action_id: UUID) -> bool:
        handle = self._action_handles.get(action_id)
        if handle is None:
            return False
        response = await _await_ros_future(handle.cancel_goal_async(), 1.0)
        goals_canceling = getattr(response, "goals_canceling", ())
        return bool(goals_canceling)

    async def publish(self, endpoint: str, interface: str, message: JSONMapping) -> None:
        node = self._require_node()
        key = (endpoint, interface)
        publisher = self._publishers.get(key)
        message_type = _ros_interface("get_message", interface)
        if publisher is None:
            publisher = node.create_publisher(message_type, endpoint, 10)
            self._publishers[key] = publisher
        instance = message_type()
        _assign_ros_message(instance, message)
        publisher.publish(instance)

    def _require_node(self) -> Any:
        if self._node is None:
            raise AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "ROS 2 transport is offline")
        return self._node


def _binding(configuration: JSONMapping) -> JSONMapping:
    nested = configuration.get("binding")
    return cast(JSONMapping, nested) if isinstance(nested, Mapping) else configuration


def _required_string(mapping: JSONMapping, key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        raise AdapterError(AdapterErrorCode.INVALID_ARGUMENTS, f"ROS 2 binding {key} is required")
    return value


def _mapped_message(
    arguments: JSONMapping, mapping_value: JSONValue, *, prefix: str
) -> dict[str, JSONValue]:
    if mapping_value is None:
        return cast(dict[str, JSONValue], _copy_json(dict(arguments)))
    if not isinstance(mapping_value, Mapping):
        raise AdapterError(AdapterErrorCode.INVALID_ARGUMENTS, "argumentMapping must be an object")
    result: dict[str, JSONValue] = {}
    for argument, target_value in mapping_value.items():
        if argument not in arguments or not isinstance(target_value, str):
            continue
        target = target_value.split(".")
        if target and target[0] == prefix:
            target = target[1:]
        if not target:
            raise AdapterError(AdapterErrorCode.INVALID_ARGUMENTS, "empty ROS field mapping")
        _set_path(result, target, arguments[argument])
    return result


def _set_path(target: dict[str, JSONValue], components: list[str], value: JSONValue) -> None:
    current = target
    for component in components[:-1]:
        existing = current.get(component)
        if not isinstance(existing, dict):
            nested: dict[str, JSONValue] = {}
            current[component] = nested
            current = nested
        else:
            current = existing
    current[components[-1]] = value


def _deep_merge(target: dict[str, JSONValue], source: JSONMapping) -> None:
    for key, value in source.items():
        current = target.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            _deep_merge(current, value)
        else:
            target[key] = _copy_json(value)


def _copy_json(value: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return {key: _copy_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_json(item) for item in value]
    return value


def _lookup(state: JSONMapping, path: str) -> JSONValue:
    value: JSONValue = dict(state)
    for component in path.split("."):
        if not isinstance(value, Mapping) or component not in value:
            return None
        value = value[component]
    return value


def _numeric_match(observed: JSONValue, expected: JSONValue, tolerance: float) -> bool:
    if isinstance(observed, bool) or isinstance(expected, bool):
        return False
    if not isinstance(observed, int | float) or not isinstance(expected, int | float):
        return False
    return abs(float(observed) - float(expected)) <= tolerance


def _failure(code: AdapterErrorCode, message: str, started_at: Any) -> ExecutionResult:
    return ExecutionResult(
        False,
        error_code=code,
        error_message=message,
        started_at=cast(Any, started_at),
        finished_at=utc_now(),
    )


def _ros_interface(function_name: str, interface: str) -> Any:
    try:
        utilities = importlib.import_module("rosidl_runtime_py.utilities")
        resolver = getattr(utilities, function_name)
        return resolver(interface)
    except (ImportError, AttributeError, ValueError) as exc:
        raise AdapterError(
            AdapterErrorCode.DEPENDENCY_UNAVAILABLE,
            f"ROS 2 interface cannot be resolved: {interface}",
        ) from exc


def _assign_ros_message(message: Any, values: JSONMapping) -> None:
    for key, value in values.items():
        if isinstance(value, Mapping):
            child = getattr(message, key)
            _assign_ros_message(child, value)
        else:
            setattr(message, key, value)


def _ros_message_mapping(message: Any) -> JSONMapping:
    try:
        convert_module = importlib.import_module("rosidl_runtime_py.convert")
        converter = convert_module.message_to_ordereddict
        converted = converter(message)
    except (ImportError, AttributeError, TypeError) as exc:
        raise AdapterError(
            AdapterErrorCode.EXECUTION_FAILED, "could not normalize ROS 2 message"
        ) from exc
    if not isinstance(converted, Mapping):
        raise AdapterError(AdapterErrorCode.EXECUTION_FAILED, "ROS 2 result is not an object")
    return cast(JSONMapping, converted)


async def _await_ros_future(future: Any, timeout_s: float) -> Any:
    loop = asyncio.get_running_loop()
    bridge: asyncio.Future[Any] = loop.create_future()

    def complete(completed: Any) -> None:
        def set_result_if_pending(result: Any) -> None:
            if not bridge.done():
                bridge.set_result(result)

        def set_exception_if_pending(exception: BaseException) -> None:
            if not bridge.done():
                bridge.set_exception(exception)

        try:
            result = completed.result()
        except BaseException as exc:
            loop.call_soon_threadsafe(set_exception_if_pending, exc)
        else:
            loop.call_soon_threadsafe(set_result_if_pending, result)

    future.add_done_callback(complete)
    async with asyncio.timeout(timeout_s):
        return await bridge
