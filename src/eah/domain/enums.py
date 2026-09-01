"""Closed domain enumerations used across the harness trust boundary."""

from __future__ import annotations

from enum import StrEnum


class CommandSource(StrEnum):
    TEXT = "TEXT"
    VOICE = "VOICE"


class RiskLevel(StrEnum):
    READ_ONLY = "READ_ONLY"
    LOW_RISK = "LOW_RISK"
    MOTION = "MOTION"
    HAZARDOUS = "HAZARDOUS"


class ConfirmationPolicy(StrEnum):
    NEVER = "NEVER"
    CONDITIONAL = "CONDITIONAL"
    ALWAYS = "ALWAYS"
    EXTERNAL_ONLY = "EXTERNAL_ONLY"


class PolicyDecisionKind(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_CONFIRMATION = "REQUIRE_CONFIRMATION"
    REQUIRE_EXTERNAL_APPROVAL = "REQUIRE_EXTERNAL_APPROVAL"


class ActionStatus(StrEnum):
    RECEIVED = "RECEIVED"
    TRANSCRIBING = "TRANSCRIBING"
    PLANNING = "PLANNING"
    VALIDATING = "VALIDATING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    QUEUED = "QUEUED"
    EXECUTING = "EXECUTING"
    VERIFYING = "VERIFYING"
    SUCCEEDED = "SUCCEEDED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_ACTION_STATUSES

    @property
    def active(self) -> bool:
        return not self.terminal


TERMINAL_ACTION_STATUSES = frozenset(
    {
        ActionStatus.SUCCEEDED,
        ActionStatus.REJECTED,
        ActionStatus.FAILED,
        ActionStatus.CANCELLED,
        ActionStatus.ABORTED,
    }
)


class VerificationType(StrEnum):
    NONE = "NONE"
    STATE_EQUALS = "STATE_EQUALS"
    STATE_TOLERANCE = "STATE_TOLERANCE"
    ADAPTER = "ADAPTER"


class ErrorCode(StrEnum):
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
    SERIAL_PROTOCOL_ERROR = "SERIAL_PROTOCOL_ERROR"
    ROS_GOAL_REJECTED = "ROS_GOAL_REJECTED"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    CONFIRMATION_INVALID = "CONFIRMATION_INVALID"
    CONFIRMATION_EXPIRED = "CONFIRMATION_EXPIRED"
    CONFIRMATION_REPLAYED = "CONFIRMATION_REPLAYED"
    POLICY_DENIED = "POLICY_DENIED"
    INVALID_TRANSITION = "INVALID_TRANSITION"


class ActorType(StrEnum):
    USER = "USER"
    SYSTEM = "SYSTEM"
    AGENT = "AGENT"
    POLICY = "POLICY"
    ADAPTER = "ADAPTER"
    SAFETY = "SAFETY"


class AdapterType(StrEnum):
    SIMULATOR = "simulator"
    PROCESS = "process"
    SERIAL = "serial"
    ROS2 = "ros2"


# Backwards-friendly spelling for callers that use "state" terminology.
ActionState = ActionStatus
