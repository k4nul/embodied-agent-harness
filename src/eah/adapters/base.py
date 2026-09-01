"""Shared adapter contracts.

The types in this module deliberately contain no agent, API, or persistence logic.  They
form the narrow, deterministic boundary used by the execution supervisor.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

type JSONScalar = str | int | float | bool | None
type JSONValue = JSONScalar | list[JSONValue] | dict[str, JSONValue]
type JSONMapping = Mapping[str, JSONValue]


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""

    return datetime.now(UTC)


class AdapterErrorCode(StrEnum):
    """Normalized adapter errors exposed to the runtime."""

    DEVICE_OFFLINE = "DEVICE_OFFLINE"
    DEVICE_BUSY = "DEVICE_BUSY"
    ADAPTER_TIMEOUT = "ADAPTER_TIMEOUT"
    EXECUTION_FAILED = "EXECUTION_FAILED"
    EXECUTION_CANCELLED = "EXECUTION_CANCELLED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    ESTOP_LATCHED = "ESTOP_LATCHED"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
    PROCESS_EXIT_NONZERO = "PROCESS_EXIT_NONZERO"
    PROCESS_SECURITY_VIOLATION = "PROCESS_SECURITY_VIOLATION"
    SERIAL_PROTOCOL_ERROR = "SERIAL_PROTOCOL_ERROR"
    ROS_GOAL_REJECTED = "ROS_GOAL_REJECTED"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"


class AdapterError(RuntimeError):
    """An adapter boundary failure with a stable machine-readable code."""

    def __init__(self, code: AdapterErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class BoundOperation:
    """A trusted registry binding translated for a particular adapter."""

    name: str
    adapter_type: str
    configuration: JSONMapping = field(default_factory=dict)
    idempotent: bool = False


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Supervisor-owned metadata for one execution attempt."""

    action_id: UUID
    request_id: UUID | None = None
    timeout_ms: int = 10_000

    def __post_init__(self) -> None:
        if self.timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """Normalized progress emitted by an adapter."""

    action_id: UUID
    sequence: int
    percent: float | None
    message: str
    timestamp: datetime = field(default_factory=utc_now)
    details: JSONMapping = field(default_factory=dict)


type ProgressCallback = Callable[[ProgressEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Normalized result from any adapter."""

    success: bool
    data: JSONMapping = field(default_factory=dict)
    error_code: AdapterErrorCode | None = None
    error_message: str | None = None
    started_at: datetime = field(default_factory=utc_now)
    finished_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if self.success and self.error_code is not None:
            raise ValueError("successful results cannot contain an error_code")
        if not self.success and self.error_code is None:
            raise ValueError("failed results require an error_code")

    @property
    def duration_ms(self) -> int:
        """Elapsed execution time rounded down to milliseconds."""

        return max(0, int((self.finished_at - self.started_at).total_seconds() * 1000))


@dataclass(frozen=True, slots=True)
class DeviceSnapshot:
    """Immutable view of adapter state at a revision."""

    device_id: str
    state: JSONMapping
    state_revision: int
    captured_at: datetime = field(default_factory=utc_now)


class VerificationType(StrEnum):
    """Verification strategies understood at the adapter boundary."""

    NONE = "NONE"
    STATE_EQUALS = "STATE_EQUALS"
    STATE_TOLERANCE = "STATE_TOLERANCE"
    ADAPTER = "ADAPTER"


@dataclass(frozen=True, slots=True)
class VerificationSpec:
    """Trusted verification configuration from a capability manifest."""

    type: VerificationType
    state_path: str | None = None
    expected_from_argument: str | None = None
    expected_value: JSONValue = None
    tolerance: float = 0.0

    def __post_init__(self) -> None:
        if self.tolerance < 0:
            raise ValueError("verification tolerance cannot be negative")


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """Evidence that post-execution state matches the requested operation."""

    success: bool
    observed: JSONValue = None
    expected: JSONValue = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class CancellationResult:
    """Result of a best-effort action cancellation."""

    accepted: bool
    action_id: UUID
    message: str


@dataclass(frozen=True, slots=True)
class StopResult:
    """Result of an out-of-band stop path."""

    success: bool
    estop_latched: bool
    stopped_action_ids: tuple[UUID, ...] = ()
    message: str = ""


class DeviceAdapter(Protocol):
    """Common asynchronous adapter interface."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def snapshot(self) -> DeviceSnapshot: ...

    async def execute(
        self,
        operation: BoundOperation,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
    ) -> ExecutionResult: ...

    async def cancel(self, action_id: UUID, reason: str) -> CancellationResult: ...

    async def stop_all(self, reason: str) -> StopResult: ...

    async def emergency_stop(self, reason: str) -> StopResult: ...

    async def verify(
        self, verification: VerificationSpec, arguments: JSONMapping
    ) -> VerificationResult: ...
