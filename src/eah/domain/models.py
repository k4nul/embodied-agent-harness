"""Typed domain objects shared by API, policy, runtime, and adapters."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .enums import (
    ActionStatus,
    AdapterType,
    CommandSource,
    ConfirmationPolicy,
    ErrorCode,
    PolicyDecisionKind,
    RiskLevel,
    VerificationType,
)
from .utils import arguments_digest as compute_arguments_digest
from .utils import ensure_utc, utc_now


class DomainModel(BaseModel):
    """Strict base model for data that crosses a trust boundary."""

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        allow_inf_nan=False,
    )


class CommandEnvelope(DomainModel):
    request_id: UUID = Field(default_factory=uuid4)
    session_id: UUID = Field(default_factory=uuid4)
    device_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=128,
            pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
        ),
    ]
    source: CommandSource = CommandSource.TEXT
    locale: Annotated[str, Field(min_length=2, max_length=35)] = "ko-KR"
    raw_text: Annotated[str, Field(min_length=1, max_length=10_000)]
    normalized_text: Annotated[str, Field(min_length=1, max_length=10_000)]
    idempotency_key: Annotated[str, Field(min_length=1, max_length=255)]
    received_at: datetime = Field(default_factory=utc_now)
    user_reference: Annotated[str, Field(min_length=1, max_length=255)] | None = None

    @field_validator("received_at")
    @classmethod
    def validate_received_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class LedState(DomainModel):
    on: bool = False


class ServoState(DomainModel):
    angle_deg: float = Field(default=90.0, ge=0, le=180)
    healthy: bool = True


class DistanceSensorState(DomainModel):
    distance_m: float = Field(default=1.2, ge=0)
    healthy: bool = True


class DeviceSnapshot(DomainModel):
    device_id: Annotated[str, Field(min_length=1, max_length=128)]
    snapshot_id: UUID = Field(default_factory=uuid4)
    online: bool
    controller_ready: bool
    estop_latched: bool
    motion_state: Annotated[str, Field(min_length=1, max_length=64)] = "IDLE"
    led: LedState = Field(default_factory=LedState)
    servo: ServoState = Field(default_factory=ServoState)
    distance_sensor: DistanceSensorState = Field(default_factory=DistanceSensorState)
    obstacle_clear: bool = True
    localization_valid: bool = True
    state_revision: int = Field(ge=0)
    captured_at: datetime = Field(default_factory=utc_now)
    adapter_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("captured_at")
    @classmethod
    def validate_captured_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    def value_at(self, dotted_path: str) -> object:
        """Read a whitelisted snapshot field using a dotted state path."""

        current: object = self.model_dump(mode="python")
        for segment in dotted_path.split("."):
            if not isinstance(current, dict) or segment not in current:
                raise KeyError(dotted_path)
            current = current[segment]
        return current


class ToolDefinition(DomainModel):
    name: Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")]
    description: Annotated[str, Field(min_length=1, max_length=1_024)]
    parameters: dict[str, Any]
    strict: bool = True

    def as_openai_tool(self) -> dict[str, object]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "strict": self.strict,
        }


class SessionTurn(DomainModel):
    role: Annotated[str, Field(pattern=r"^(user|assistant)$")]
    text: Annotated[str, Field(max_length=4_000)]


class SessionContext(DomainModel):
    turns: list[SessionTurn] = Field(default_factory=list, max_length=5)
    max_characters: int = Field(default=8_000, ge=1, le=50_000)

    @field_validator("turns")
    @classmethod
    def validate_budget(cls, value: list[SessionTurn]) -> list[SessionTurn]:
        # The configured limit is applied by the session loader; this closed upper bound
        # prevents untrusted history from growing without limit at model validation time.
        if sum(len(turn.text) for turn in value) > 20_000:
            raise ValueError("session context exceeds maximum safe size")
        return value


class PolicyDecision(DomainModel):
    decision: PolicyDecisionKind
    rule_ids: list[str]
    human_readable_reason: str
    evaluated_at: datetime = Field(default_factory=utc_now)
    policy_version: str
    state_snapshot_id: UUID
    capability_id: str
    arguments_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("evaluated_at")
    @classmethod
    def validate_evaluated_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class VerificationResult(DomainModel):
    success: bool
    verification_type: VerificationType = VerificationType.NONE
    expected: object | None = None
    actual: object | None = None
    message: str = ""


class ExecutionResult(DomainModel):
    success: bool
    result: dict[str, Any] = Field(default_factory=dict)
    error_code: ErrorCode | None = None
    error_message: str | None = None
    duration_ms: int = Field(default=0, ge=0)
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    stdout: str | None = None
    stderr: str | None = None
    exit_code: int | None = None


class CancellationResult(DomainModel):
    accepted: bool
    action_id: UUID
    message: str = ""


class StopResult(DomainModel):
    success: bool
    estop_latched: bool = False
    stopped_action_ids: list[UUID] = Field(default_factory=list)
    message: str = ""


class BoundOperation(DomainModel):
    capability_id: str
    operation: str
    adapter_type: AdapterType
    binding: dict[str, Any] = Field(default_factory=dict)


class ExecutionContext(DomainModel):
    action_id: UUID
    request_id: UUID
    device_id: str
    timeout_ms: int = Field(gt=0)
    cancellable: bool
    idempotent: bool


class ProgressEvent(DomainModel):
    action_id: UUID
    progress: float = Field(ge=0, le=1)
    message: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ActionRecord(DomainModel):
    action_id: UUID = Field(default_factory=uuid4)
    request_id: UUID
    session_id: UUID
    device_id: str
    capability_id: str
    tool_name: str
    validated_arguments: dict[str, Any] = Field(default_factory=dict)
    arguments_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    risk_level: RiskLevel
    confirmation_policy: ConfirmationPolicy
    status: ActionStatus = ActionStatus.RECEIVED
    policy_decision: PolicyDecision | None = None
    prompt_version: str
    model_name: str
    provider_name: str
    state_revision_before: int | None = Field(default=None, ge=0)
    state_revision_after: int | None = Field(default=None, ge=0)
    execution_started_at: datetime | None = None
    execution_finished_at: datetime | None = None
    verification_result: VerificationResult | None = None
    error_code: ErrorCode | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("execution_started_at", "execution_finished_at", "created_at", "updated_at")
    @classmethod
    def validate_action_timestamps(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @model_validator(mode="after")
    def validate_arguments_digest(self) -> ActionRecord:
        expected = compute_arguments_digest(self.validated_arguments)
        if self.arguments_digest != expected:
            raise ValueError("arguments_digest does not match validated_arguments")
        if self.policy_decision is not None:
            if self.policy_decision.arguments_digest != self.arguments_digest:
                raise ValueError("policy decision is bound to different arguments")
            if self.policy_decision.capability_id != self.capability_id:
                raise ValueError("policy decision is bound to a different capability")
        return self
