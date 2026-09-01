"""Async serial adapter with correlation, heartbeat, and priority stop traffic."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import itertools
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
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
from eah.adapters.serial_protocol import (
    DEFAULT_MAX_FRAME_BYTES,
    JsonlFrameParser,
    decode_frame,
    encode_frame,
)

SerialAuditCallback = Callable[[str, JSONMapping], Awaitable[None]]
FakeResponder = Callable[
    [dict[str, JSONValue]], dict[str, JSONValue] | list[dict[str, JSONValue]] | None
]


class SerialTransport(Protocol):
    """Minimal byte transport, separated for real and fake serial testing."""

    @property
    def connected(self) -> bool: ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def readline(self) -> bytes: ...

    async def write(self, data: bytes) -> None: ...


@dataclass(frozen=True, slots=True)
class SerialAdapterConfig:
    """Trusted timing and framing limits for one serial device."""

    device_id: str
    command_timeout_ms: int = 2_000
    read_timeout_ms: int = 500
    heartbeat_interval_ms: int = 1_000
    heartbeat_timeout_ms: int = 4_000
    reconnect_initial_ms: int = 100
    reconnect_max_ms: int = 2_000
    reconnect_attempts: int = 5
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    idempotent_retries: int = 1

    def __post_init__(self) -> None:
        positive = (
            self.command_timeout_ms,
            self.read_timeout_ms,
            self.heartbeat_interval_ms,
            self.heartbeat_timeout_ms,
            self.reconnect_initial_ms,
            self.reconnect_max_ms,
            self.reconnect_attempts,
            self.max_frame_bytes,
        )
        if any(value <= 0 for value in positive):
            raise ValueError("serial timing, retry count, and frame limits must be positive")
        if self.idempotent_retries < 0:
            raise ValueError("idempotent_retries cannot be negative")
        if self.heartbeat_timeout_ms <= self.heartbeat_interval_ms:
            raise ValueError("heartbeat timeout must exceed its interval")


@dataclass(slots=True)
class _PendingCommand:
    request_id: str
    action_id: UUID
    operation: str
    future: asyncio.Future[dict[str, JSONValue]]


@dataclass(order=True, slots=True)
class _QueuedWrite:
    priority: int
    order: int
    data: bytes = field(compare=False)
    completion: asyncio.Future[None] = field(compare=False)
    sequence: int | None = field(compare=False, default=None)


class SerialAdapter:
    """High-level device operations over the versioned JSONL protocol."""

    adapter_type = "serial"
    supported_operations = frozenset(
        {
            "get_state",
            "read_distance",
            "set_led",
            "set_servo_angle",
            "stop_all",
            "emergency_stop",
        }
    )

    def __init__(
        self,
        transport: SerialTransport,
        config: SerialAdapterConfig,
        *,
        audit: SerialAuditCallback | None = None,
    ) -> None:
        self.transport = transport
        self.config = config
        self.device_id = config.device_id
        self._audit_callback = audit or _no_audit
        self._parser = JsonlFrameParser(max_frame_bytes=config.max_frame_bytes)
        self._parser_issue_count = 0
        self._write_queue: asyncio.PriorityQueue[_QueuedWrite] = asyncio.PriorityQueue()
        self._write_counter = itertools.count()
        self._sequence_counter = itertools.count(1)
        self._pending: dict[int, _PendingCommand] = {}
        self._action_sequences: dict[UUID, set[int]] = {}
        self._pending_lock = asyncio.Lock()
        self._transport_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._state: dict[str, JSONValue] = {
            "online": False,
            "controller_ready": False,
            "estop_latched": False,
        }
        self._state_revision = 0
        self._last_telemetry_revision = -1
        self._telemetry_event = asyncio.Event()
        self._reader_task: asyncio.Task[None] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._closing = False
        self._last_received = time.monotonic()
        self._recent_responses: deque[tuple[int, str]] = deque(maxlen=256)

    async def connect(self) -> None:
        """Connect with bounded backoff and start background protocol workers."""

        if self._reader_task is not None:
            return
        self._closing = False
        connected = await self._connect_with_backoff()
        if not connected:
            raise AdapterError(
                AdapterErrorCode.DEVICE_OFFLINE, "serial reconnect attempts exhausted"
            )
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name=f"{self.device_id}-serial-read"
        )
        self._writer_task = asyncio.create_task(
            self._writer_loop(), name=f"{self.device_id}-serial-write"
        )
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"{self.device_id}-serial-heartbeat"
        )

    async def disconnect(self) -> None:
        """Stop workers, fail waiters, and close the byte transport."""

        self._closing = True
        tasks = tuple(
            task
            for task in (self._reader_task, self._writer_task, self._heartbeat_task)
            if task is not None
        )
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._reader_task = None
        self._writer_task = None
        self._heartbeat_task = None
        await self._fail_all_pending(AdapterErrorCode.DEVICE_OFFLINE, "serial adapter disconnected")
        await self._fail_queued_writes("serial adapter disconnected")
        await self.transport.disconnect()
        await self._mark_online(False)

    async def snapshot(self) -> DeviceSnapshot:
        """Return the most recent CRC-validated telemetry snapshot."""

        async with self._state_lock:
            state = cast(JSONMapping, _deep_copy_json(self._state))
            revision = self._state_revision
        return DeviceSnapshot(self.device_id, state, revision)

    async def wait_for_telemetry(self, minimum_revision: int, timeout_s: float) -> DeviceSnapshot:
        """Wait deterministically for a device telemetry revision (primarily startup/tests)."""

        if minimum_revision < 0 or timeout_s <= 0:
            raise ValueError("telemetry revision and timeout must be positive")
        async with asyncio.timeout(timeout_s):
            while self._last_telemetry_revision < minimum_revision:
                self._telemetry_event.clear()
                if self._last_telemetry_revision >= minimum_revision:
                    break
                await self._telemetry_event.wait()
        return await self.snapshot()

    async def execute(
        self,
        operation: BoundOperation,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
    ) -> ExecutionResult:
        """Send one correlated command, retrying only an idempotent timeout."""

        started_at = utc_now()
        if operation.name not in self.supported_operations:
            return _serial_failure(
                AdapterErrorCode.UNSUPPORTED_OPERATION,
                f"unsupported serial operation: {operation.name}",
                started_at,
            )
        snapshot = await self.snapshot()
        if snapshot.state.get("online") is not True:
            return _serial_failure(
                AdapterErrorCode.DEVICE_OFFLINE, "serial device is offline", started_at
            )
        if (
            operation.name not in {"get_state", "read_distance", "stop_all", "emergency_stop"}
            and snapshot.state.get("estop_latched") is True
        ):
            return _serial_failure(
                AdapterErrorCode.ESTOP_LATCHED, "device E-Stop is latched", started_at
            )
        await progress(ProgressEvent(context.action_id, 1, 0.0, "serial command sent"))
        timeout_ms = min(context.timeout_ms, self.config.command_timeout_ms)
        try:
            response = await self._request(
                operation.name,
                arguments,
                context.action_id,
                str(context.request_id or context.action_id),
                priority=10,
                timeout_ms=timeout_ms,
                retries=self.config.idempotent_retries if operation.idempotent else 0,
            )
        except AdapterError as exc:
            return _serial_failure(exc.code, str(exc), started_at)
        if response.get("ok") is not True:
            code = _response_error_code(response)
            message = response.get("error")
            return _serial_failure(
                code,
                str(message) if message is not None else "device rejected serial command",
                started_at,
                {"response": response},
            )
        result = response.get("result")
        data: JSONMapping = dict(result) if isinstance(result, Mapping) else {"result": result}
        await progress(ProgressEvent(context.action_id, 2, 100.0, "serial command completed"))
        return ExecutionResult(True, data, started_at=started_at, finished_at=utc_now())

    async def _request(
        self,
        operation: str,
        arguments: JSONMapping,
        action_id: UUID,
        request_id: str,
        *,
        priority: int,
        timeout_ms: int,
        retries: int,
    ) -> dict[str, JSONValue]:
        last_error: AdapterError | None = None
        for _attempt in range(retries + 1):
            sequence = next(self._sequence_counter)
            loop = asyncio.get_running_loop()
            future: asyncio.Future[dict[str, JSONValue]] = loop.create_future()
            pending = _PendingCommand(request_id, action_id, operation, future)
            async with self._pending_lock:
                self._pending[sequence] = pending
                self._action_sequences.setdefault(action_id, set()).add(sequence)
            frame: dict[str, JSONValue] = {
                "v": 1,
                "type": "command",
                "seq": sequence,
                "request_id": request_id,
                "operation": operation,
                "args": dict(arguments),
            }
            try:
                await self._enqueue(frame, priority)
                async with asyncio.timeout(timeout_ms / 1000):
                    return await future
            except TimeoutError:
                last_error = AdapterError(
                    AdapterErrorCode.ADAPTER_TIMEOUT, "serial command response timed out"
                )
            except AdapterError as exc:
                last_error = exc
                break
            finally:
                async with self._pending_lock:
                    self._pending.pop(sequence, None)
                    sequences = self._action_sequences.get(action_id)
                    if sequences is not None:
                        sequences.discard(sequence)
                        if not sequences:
                            self._action_sequences.pop(action_id, None)
                if future.done() and not future.cancelled():
                    _ = future.exception()
        assert last_error is not None
        raise last_error

    async def _enqueue(self, frame: JSONMapping, priority: int) -> None:
        if not self.transport.connected:
            raise AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "serial transport is disconnected")
        loop = asyncio.get_running_loop()
        completion: asyncio.Future[None] = loop.create_future()
        queued = _QueuedWrite(
            priority,
            next(self._write_counter),
            encode_frame(frame, max_frame_bytes=self.config.max_frame_bytes),
            completion,
            cast(int, frame.get("seq")) if isinstance(frame.get("seq"), int) else None,
        )
        await self._write_queue.put(queued)
        await completion

    async def _writer_loop(self) -> None:
        while True:
            queued = await self._write_queue.get()
            try:
                if queued.sequence is not None and not await self._is_pending(queued.sequence):
                    if not queued.completion.done():
                        queued.completion.set_exception(
                            AdapterError(
                                AdapterErrorCode.EXECUTION_CANCELLED,
                                "serial command was cancelled before write",
                            )
                        )
                    continue
                await self.transport.write(queued.data)
            except asyncio.CancelledError:
                if not queued.completion.done():
                    queued.completion.set_exception(
                        AdapterError(
                            AdapterErrorCode.DEVICE_OFFLINE,
                            "serial writer stopped before command write",
                        )
                    )
                raise
            except (OSError, RuntimeError) as exc:
                if not queued.completion.done():
                    queued.completion.set_exception(
                        AdapterError(AdapterErrorCode.DEVICE_OFFLINE, "serial write failed")
                    )
                await self._on_connection_loss(f"write failure: {exc.__class__.__name__}")
            else:
                if not queued.completion.done():
                    queued.completion.set_result(None)
            finally:
                self._write_queue.task_done()

    async def _is_pending(self, sequence: int) -> bool:
        async with self._pending_lock:
            return sequence in self._pending

    async def _reader_loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(self.config.read_timeout_ms / 1000):
                    line = await self.transport.readline()
                if not line:
                    raise OSError("serial stream closed")
                frames = self._parser.feed(line)
                await self._audit_new_parser_issues()
                for frame in frames:
                    await self._handle_frame(frame)
            except TimeoutError:
                continue
            except (OSError, RuntimeError):
                await self._on_connection_loss("serial read failed")
                if self._closing:
                    return

    async def _handle_frame(self, frame: dict[str, JSONValue]) -> None:
        self._last_received = time.monotonic()
        frame_type = frame.get("type")
        if frame_type == "response":
            await self._handle_response(frame)
        elif frame_type == "telemetry":
            await self._handle_telemetry(frame)
        elif frame_type == "heartbeat":
            await self._mark_online(True)

    async def _handle_response(self, frame: dict[str, JSONValue]) -> None:
        sequence = frame.get("seq")
        request_id = frame.get("request_id")
        if (
            not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or not isinstance(request_id, str)
        ):
            return
        correlation = (sequence, request_id)
        if correlation in self._recent_responses:
            await self._audit_callback(
                "serial.duplicate_response", {"device_id": self.device_id, "seq": sequence}
            )
            return
        async with self._pending_lock:
            pending = self._pending.get(sequence)
        if pending is None or pending.request_id != request_id:
            await self._audit_callback(
                "serial.uncorrelated_response", {"device_id": self.device_id, "seq": sequence}
            )
            return
        self._recent_responses.append(correlation)
        if not pending.future.done():
            pending.future.set_result(frame)

    async def _handle_telemetry(self, frame: dict[str, JSONValue]) -> None:
        revision = frame.get("state_revision")
        state = frame.get("state")
        if (
            not isinstance(revision, int)
            or isinstance(revision, bool)
            or not isinstance(state, Mapping)
        ):
            return
        async with self._state_lock:
            if revision <= self._last_telemetry_revision:
                return
            self._state = _normalize_telemetry_state(cast(JSONMapping, state))
            self._state["online"] = True
            self._state["telemetry_state_revision"] = revision
            self._state_revision = max(self._state_revision + 1, revision)
            self._last_telemetry_revision = revision
            self._telemetry_event.set()

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.heartbeat_interval_ms / 1000)
            elapsed_ms = (time.monotonic() - self._last_received) * 1000
            if elapsed_ms > self.config.heartbeat_timeout_ms:
                await self._mark_online(False)
                await self._audit_callback(
                    "serial.heartbeat_timeout", {"device_id": self.device_id}
                )
            if self.transport.connected:
                heartbeat: dict[str, JSONValue] = {
                    "v": 1,
                    "type": "heartbeat",
                    "monotonic_ms": int(time.monotonic() * 1000),
                }
                try:
                    await self._enqueue(heartbeat, 20)
                except AdapterError:
                    await self._on_connection_loss("heartbeat write failed")

    async def _connect_with_backoff(self) -> bool:
        delay_ms = self.config.reconnect_initial_ms
        async with self._transport_lock:
            if self.transport.connected:
                await self._mark_online(True)
                return True
            for attempt in range(self.config.reconnect_attempts):
                try:
                    await self.transport.connect()
                except AdapterError as exc:
                    if exc.code is AdapterErrorCode.DEPENDENCY_UNAVAILABLE:
                        raise
                    if attempt + 1 >= self.config.reconnect_attempts:
                        break
                    await asyncio.sleep(delay_ms / 1000)
                    delay_ms = min(delay_ms * 2, self.config.reconnect_max_ms)
                    continue
                except (OSError, RuntimeError):
                    if attempt + 1 >= self.config.reconnect_attempts:
                        break
                    await asyncio.sleep(delay_ms / 1000)
                    delay_ms = min(delay_ms * 2, self.config.reconnect_max_ms)
                    continue
                self._last_received = time.monotonic()
                await self._mark_online(True)
                await self._audit_callback(
                    "adapter.connection_changed",
                    {"device_id": self.device_id, "online": True},
                )
                return True
        await self._mark_online(False)
        return False

    async def _on_connection_loss(self, reason: str) -> None:
        async with self._pending_lock:
            active_motion = any(
                pending.operation == "set_servo_angle" for pending in self._pending.values()
            )
        if active_motion:
            await self._attempt_stop_after_link_failure(reason)
        await self._mark_online(False)
        await self._fail_all_pending(AdapterErrorCode.DEVICE_OFFLINE, reason)
        await self._audit_callback(
            "adapter.connection_changed",
            {"device_id": self.device_id, "online": False, "reason": reason},
        )
        if not self._closing:
            await self._connect_with_backoff()

    async def _attempt_stop_after_link_failure(self, reason: str) -> None:
        sequence = next(self._sequence_counter)
        frame: dict[str, JSONValue] = {
            "v": 1,
            "type": "command",
            "seq": sequence,
            "request_id": f"link-loss-{sequence}",
            "operation": "stop_all",
            "args": {},
        }
        try:
            await self.transport.write(
                encode_frame(frame, max_frame_bytes=self.config.max_frame_bytes)
            )
            sent = True
        except (OSError, RuntimeError):
            sent = False
        await self._audit_callback(
            "serial.link_loss_stop_attempt",
            {
                "device_id": self.device_id,
                "sent": sent,
                "reason": reason,
            },
        )

    async def _fail_all_pending(self, code: AdapterErrorCode, message: str) -> None:
        async with self._pending_lock:
            pending = tuple(self._pending.values())
        for command in pending:
            if not command.future.done():
                command.future.set_exception(AdapterError(code, message))

    async def _fail_queued_writes(self, message: str) -> None:
        while not self._write_queue.empty():
            queued = self._write_queue.get_nowait()
            if not queued.completion.done():
                queued.completion.set_exception(
                    AdapterError(AdapterErrorCode.DEVICE_OFFLINE, message)
                )
            self._write_queue.task_done()

    async def _mark_online(self, online: bool) -> None:
        async with self._state_lock:
            changed = self._state.get("online") is not online
            self._state["online"] = online
            self._state["controller_ready"] = online
            if changed:
                self._state_revision += 1

    async def _audit_new_parser_issues(self) -> None:
        issues = self._parser.issues[self._parser_issue_count :]
        self._parser_issue_count = len(self._parser.issues)
        for issue in issues:
            await self._audit_callback(
                "serial.invalid_frame",
                {"device_id": self.device_id, "reason": issue.reason},
            )

    async def cancel(self, action_id: UUID, reason: str) -> CancellationResult:
        """Cancel a command locally and send the independent stop operation."""

        del reason
        async with self._pending_lock:
            sequences = tuple(self._action_sequences.get(action_id, ()))
            for sequence in sequences:
                pending = self._pending.pop(sequence, None)
                if pending is not None and not pending.future.done():
                    pending.future.set_exception(
                        AdapterError(
                            AdapterErrorCode.EXECUTION_CANCELLED,
                            "serial action cancelled by supervisor",
                        )
                    )
            self._action_sequences.pop(action_id, None)
        if not sequences:
            return CancellationResult(False, action_id, "action is not active")
        await self._control_stop("stop_all", action_id)
        return CancellationResult(True, action_id, "serial cancellation and stop requested")

    async def stop_all(self, reason: str) -> StopResult:
        """Place stop traffic ahead of normal commands in the priority queue."""

        del reason
        active = await self._cancel_normal_pending()
        success = await self._control_stop("stop_all", UUID(int=0))
        snapshot = await self.snapshot()
        return StopResult(
            success,
            snapshot.state.get("estop_latched") is True,
            active,
            "serial stop command sent" if success else "serial stop command failed",
        )

    async def emergency_stop(self, reason: str) -> StopResult:
        """Latch local state immediately, then attempt the priority E-Stop command."""

        del reason
        active = await self._cancel_normal_pending()
        async with self._state_lock:
            self._state["estop_latched"] = True
            self._state_revision += 1
        success = await self._control_stop("emergency_stop", UUID(int=0))
        return StopResult(success, True, active, "serial E-Stop latched")

    async def _cancel_normal_pending(self) -> tuple[UUID, ...]:
        async with self._pending_lock:
            action_ids = tuple(self._action_sequences)
            pending = tuple(self._pending.values())
            self._pending.clear()
            self._action_sequences.clear()
        for command in pending:
            if not command.future.done():
                command.future.set_exception(
                    AdapterError(AdapterErrorCode.EXECUTION_CANCELLED, "stopped by safety control")
                )
        return action_ids

    async def _control_stop(self, operation: str, action_id: UUID) -> bool:
        if not self.transport.connected:
            return False
        try:
            response = await self._request(
                operation,
                {},
                action_id,
                f"safety-{action_id}",
                priority=0,
                timeout_ms=self.config.command_timeout_ms,
                retries=0,
            )
        except AdapterError:
            return False
        return response.get("ok") is True

    async def verify(
        self, verification: VerificationSpec, arguments: JSONMapping
    ) -> VerificationResult:
        """Verify against the most recent revisioned telemetry."""

        if verification.type is VerificationType.NONE:
            return VerificationResult(True, message="no verification required")
        if verification.state_path is None:
            return VerificationResult(False, message="verification state path is missing")
        snapshot = await self.snapshot()
        observed = _lookup(snapshot.state, verification.state_path)
        expected = verification.expected_value
        if verification.expected_from_argument is not None:
            expected = arguments.get(verification.expected_from_argument)
        if verification.type is VerificationType.STATE_EQUALS:
            success = observed == expected
        elif verification.type is VerificationType.STATE_TOLERANCE:
            success = _numeric_match(observed, expected, verification.tolerance)
        else:
            success = False
        return VerificationResult(
            success,
            observed,
            expected,
            "telemetry verification succeeded" if success else "telemetry verification failed",
        )


class PySerialTransport:  # pragma: no cover - requires an attached optional serial runtime
    """Optional pyserial-asyncio transport, imported only when configured."""

    def __init__(self, port: str, baudrate: int = 115_200) -> None:
        if not port:
            raise ValueError("serial port cannot be empty")
        self._port = port
        self._baudrate = baudrate
        self._reader: asyncio.StreamReader | None = None
        self._writer: Any = None

    @property
    def connected(self) -> bool:
        return self._reader is not None and self._writer is not None

    async def connect(self) -> None:
        try:
            module = importlib.import_module("serial_asyncio")
        except ImportError as exc:
            raise AdapterError(
                AdapterErrorCode.DEPENDENCY_UNAVAILABLE,
                "serial extra is required for PySerialTransport",
            ) from exc
        open_connection = cast(
            Callable[..., Awaitable[tuple[asyncio.StreamReader, Any]]],
            module.open_serial_connection,
        )
        self._reader, self._writer = await open_connection(url=self._port, baudrate=self._baudrate)

    async def disconnect(self) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            writer.close()
            wait_closed = getattr(writer, "wait_closed", None)
            if callable(wait_closed):
                await wait_closed()

    async def readline(self) -> bytes:
        if self._reader is None:
            raise OSError("serial transport is disconnected")
        return await self._reader.readline()

    async def write(self, data: bytes) -> None:
        if self._writer is None:
            raise OSError("serial transport is disconnected")
        self._writer.write(data)
        await self._writer.drain()


class FakeSerialTransport:
    """In-memory transport for deterministic protocol and adapter tests."""

    def __init__(self, responder: FakeResponder | None = None) -> None:
        self.responder = responder
        self._connected = False
        self._incoming: asyncio.Queue[bytes] = asyncio.Queue()
        self.writes: list[dict[str, JSONValue]] = []
        self.connect_failures = 0
        self.connect_attempts = 0
        self.write_failures = 0

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self.connect_attempts += 1
        if self.connect_failures > 0:
            self.connect_failures -= 1
            raise OSError("injected connection failure")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def readline(self) -> bytes:
        if not self._connected:
            raise OSError("fake serial transport is disconnected")
        return await self._incoming.get()

    async def write(self, data: bytes) -> None:
        if not self._connected:
            raise OSError("fake serial transport is disconnected")
        if self.write_failures > 0:
            self.write_failures -= 1
            self._connected = False
            raise OSError("injected write failure")
        frame = decode_frame(data)
        self.writes.append(frame)
        if self.responder is None:
            return
        responses = self.responder(frame)
        if responses is None:
            return
        if isinstance(responses, list):
            for response in responses:
                await self.emit(response)
        else:
            await self.emit(responses)

    async def emit(self, frame: JSONMapping) -> None:
        await self._incoming.put(encode_frame(frame))

    async def emit_raw(self, data: bytes) -> None:
        await self._incoming.put(data)

    async def lose_connection(self) -> None:
        self._connected = False
        await self._incoming.put(b"")


async def _no_audit(_event: str, _payload: JSONMapping) -> None:
    return None


def _deep_copy_json(value: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return {key: _deep_copy_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_deep_copy_json(item) for item in value]
    return value


def _normalize_telemetry_state(state: JSONMapping) -> dict[str, JSONValue]:
    """Map reference-firmware flat telemetry into the canonical device snapshot shape."""

    normalized = cast(dict[str, JSONValue], _deep_copy_json(dict(state)))
    led_on = state.get("led_on")
    if isinstance(led_on, bool):
        normalized["led"] = {"on": led_on}
    servo_angle = state.get("servo_angle_deg")
    servo_healthy = state.get("servo_healthy")
    if isinstance(servo_angle, int | float) and not isinstance(servo_angle, bool):
        normalized["servo"] = {
            "angle_deg": servo_angle,
            "healthy": servo_healthy if isinstance(servo_healthy, bool) else True,
        }
    distance = state.get("distance_m")
    distance_healthy = state.get("distance_sensor_healthy")
    if isinstance(distance, int | float) and not isinstance(distance, bool):
        normalized["distance_sensor"] = {
            "distance_m": distance,
            "healthy": distance_healthy if isinstance(distance_healthy, bool) else distance >= 0,
        }
    estop_latched = normalized.get("estop_latched") is True
    normalized.setdefault("controller_ready", not estop_latched)
    return normalized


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


def _response_error_code(response: JSONMapping) -> AdapterErrorCode:
    raw_error = response.get("error_code")
    if isinstance(raw_error, str):
        with contextlib.suppress(ValueError):
            return AdapterErrorCode(raw_error)
    return AdapterErrorCode.EXECUTION_FAILED


def _serial_failure(
    code: AdapterErrorCode,
    message: str,
    started_at: object,
    data: JSONMapping | None = None,
) -> ExecutionResult:
    return ExecutionResult(
        False,
        data or {},
        code,
        message,
        cast(datetime, started_at),
        utc_now(),
    )
