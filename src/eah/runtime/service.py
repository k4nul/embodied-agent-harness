"""Vertical command pipeline from untrusted text to policy-enforced execution."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from eah.agent import (
    AIProvider,
    ClarificationOutcome,
    NoActionOutcome,
    ProviderErrorOutcome,
    RejectedOutcome,
    ToolCallOutcome,
)
from eah.audit import AuditLog
from eah.capabilities import CapabilityManifest, CapabilityRegistry, RegistryValidationError
from eah.domain import (
    ActionRecord,
    ActionStateMachine,
    ActionStatus,
    ActorType,
    CommandEnvelope,
    CommandSource,
    ConfirmationPolicy,
    DeviceSnapshot,
    ErrorCode,
    ExecutionResult,
    InvalidActionTransition,
    PolicyDecision,
    PolicyDecisionKind,
    RiskLevel,
    SessionContext,
    SessionTurn,
    arguments_digest,
)
from eah.persistence import (
    ActionRepository,
    CommandRepository,
    CommandRequestRow,
    DuplicateIdempotencyKeyError,
)
from eah.policy import (
    ConfirmationChallenge,
    ConfirmationError,
    ConfirmationManager,
    PolicyContext,
    PolicyEngine,
)
from eah.runtime.supervisor import ExecutionSupervisor
from eah.safety import SafetySupervisor
from eah.voice import FastPathIntent, match_fast_path, normalize_utterance


class CommandResponse(BaseModel):
    """Stable command response used by API, CLI, and demo."""

    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    action_id: UUID | None = None
    status: str
    message: str
    requires_confirmation: bool = False
    confirmation: ConfirmationChallenge | None = None
    capability_id: str | None = None
    validated_arguments: dict[str, object] = Field(default_factory=dict)
    risk_level: RiskLevel | None = None
    policy_decision: PolicyDecision | None = None
    result: ExecutionResult | dict[str, object] | None = None
    transcript: str | None = None
    idempotent_replay: bool = False


class CommandServiceError(RuntimeError):
    """Expected command boundary error with an HTTP-friendly code."""

    def __init__(self, error_code: str, detail: str, *, status_code: int = 400) -> None:
        self.error_code = error_code
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


class PolicyPreExecutionValidator:
    """Re-evaluate the exact approved action against state held under the device lock."""

    def __init__(self, policy: PolicyEngine, audit: AuditLog) -> None:
        self._policy = policy
        self._audit = audit

    async def __call__(
        self,
        action: ActionRecord,
        capability: CapabilityManifest,
        snapshot: DeviceSnapshot,
        confirmation_satisfied: bool,
        expected_state_revision: int | None,
    ) -> PolicyDecision:
        previous = action.policy_decision
        decision = self._policy.evaluate(
            capability.capability_id,
            action.validated_arguments,
            snapshot,
            device_id=action.device_id,
            context=PolicyContext(
                confirmation_valid=confirmation_satisfied,
                expected_state_revision=expected_state_revision,
            ),
        )
        if previous is None or previous.decision is not PolicyDecisionKind.ALLOW:
            decision = decision.model_copy(
                update={
                    "decision": PolicyDecisionKind.DENY,
                    "rule_ids": [*decision.rule_ids, "policy.prior_approval"],
                    "human_readable_reason": (
                        "Execution requires a prior local ALLOW policy decision."
                    ),
                }
            )
        elif previous.policy_version != decision.policy_version:
            decision = decision.model_copy(
                update={
                    "decision": PolicyDecisionKind.DENY,
                    "rule_ids": [*decision.rule_ids, "policy.version_unchanged"],
                    "human_readable_reason": (
                        "Policy version changed after approval; a new request is required."
                    ),
                }
            )
        await self._audit.append(
            "policy.decision",
            actor_type=ActorType.POLICY,
            payload={"phase": "pre_execution", **decision.model_dump(mode="json")},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        return decision


class CommandService:
    """Orchestrate planner, registry, policy, confirmation, and execution."""

    def __init__(
        self,
        *,
        registry: CapabilityRegistry,
        policy: PolicyEngine,
        confirmation: ConfirmationManager,
        execution: ExecutionSupervisor,
        safety: SafetySupervisor,
        provider: AIProvider,
        prompt_version: str,
        commands: CommandRepository,
        actions: ActionRepository,
        audit: AuditLog,
    ) -> None:
        self.registry = registry
        self.policy = policy
        self.confirmation = confirmation
        self.execution = execution
        self.safety = safety
        self.provider = provider
        self.prompt_version = prompt_version
        self.commands = commands
        self.actions = actions
        self.audit = audit
        self._state_machine = ActionStateMachine()
        self._idempotency_lock = asyncio.Lock()
        self._responses: dict[str, CommandResponse] = {}
        self._results: dict[UUID, ExecutionResult] = {}
        self._session_turns: defaultdict[UUID, list[SessionTurn]] = defaultdict(list)

    async def text_command(
        self,
        *,
        device_id: str,
        text: str,
        idempotency_key: str,
        session_id: UUID | None = None,
        locale: str = "ko-KR",
        source: CommandSource = CommandSource.TEXT,
        transcript: str | None = None,
    ) -> CommandResponse:
        """Process one untrusted text command without permitting compound actions."""

        if not text.strip():
            raise CommandServiceError("EMPTY_COMMAND", "명령 텍스트가 비어 있습니다.")
        if len(text) > 10_000:
            raise CommandServiceError(
                "COMMAND_TOO_LARGE", "명령 텍스트가 너무 깁니다.", status_code=413
            )
        if not idempotency_key or len(idempotency_key) > 255:
            raise CommandServiceError(
                "INVALID_IDEMPOTENCY_KEY", "유효한 idempotency key가 필요합니다."
            )
        async with self._idempotency_lock:
            replay = await self._idempotent_response(
                idempotency_key,
                device_id=device_id,
                text=text,
                locale=locale,
                source=source,
                session_id=session_id,
            )
            if replay is not None:
                return replay
            normalized = normalize_utterance(text)
            command = CommandEnvelope(
                session_id=session_id or uuid4(),
                device_id=device_id,
                source=source,
                locale=locale,
                raw_text=text,
                normalized_text=normalized,
                idempotency_key=idempotency_key,
            )
            try:
                self.registry.get_device(device_id)
            except KeyError as error:
                raise CommandServiceError("UNKNOWN_DEVICE", str(error), status_code=404) from error
            try:
                await self.commands.add(command)
            except DuplicateIdempotencyKeyError as error:
                replay = await self._idempotent_response(
                    idempotency_key,
                    device_id=device_id,
                    text=text,
                    locale=locale,
                    source=source,
                    session_id=session_id,
                )
                if replay is None:
                    raise CommandServiceError(
                        "IDEMPOTENCY_KEY_CONFLICT",
                        "idempotency key를 안전하게 재사용할 수 없습니다.",
                        status_code=409,
                    ) from error
                return replay
            await self.audit.append(
                "command.received",
                actor_type=ActorType.USER,
                payload={"source": source.value, "locale": locale, "text": text},
                request_id=command.request_id,
                device_id=device_id,
            )
        # Planning and physical execution deliberately occur outside the short
        # idempotency critical section. A later stop request must never wait for them.
        fast_path = match_fast_path(text)
        if fast_path.intent is not FastPathIntent.NONE:
            response = await self._safety_fast_path(command, fast_path.intent)
        else:
            response = await self._planned_command(command)
        response.transcript = transcript
        async with self._idempotency_lock:
            self._responses[idempotency_key] = response.model_copy(deep=True)
        return response

    async def confirm_action(self, action_id: UUID, token: str) -> CommandResponse:
        """Consume a bound token only after fresh state and policy evaluation."""

        action = await self.actions.get(action_id)
        if action is None:
            raise CommandServiceError(
                "ACTION_NOT_FOUND", "Action을 찾을 수 없습니다.", status_code=404
            )
        if action.status is not ActionStatus.AWAITING_CONFIRMATION:
            raise CommandServiceError(
                "CONFIRMATION_REPLAYED",
                "이 Action은 확인을 기다리는 상태가 아닙니다.",
                status_code=409,
            )
        snapshot = await self.execution.snapshot(action.device_id)
        active = await self.execution.active_action_ids(action.device_id)
        decision = self.policy.evaluate(
            action.capability_id,
            action.validated_arguments,
            snapshot,
            device_id=action.device_id,
            context=PolicyContext(confirmation_valid=True, active_action_ids=active),
        )
        action.policy_decision = decision
        policy_revalidated = decision.decision is PolicyDecisionKind.ALLOW
        if not policy_revalidated:
            await self._transition(action, ActionStatus.REJECTED)
            action.error_code = ErrorCode.POLICY_DENIED
            action.error_message = decision.human_readable_reason
            await self._save_action(action, actor=ActorType.POLICY)
            raise CommandServiceError(
                "POLICY_REVALIDATION_FAILED",
                decision.human_readable_reason,
                status_code=409,
            )
        try:
            await self.confirmation.consume(
                token,
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=action.arguments_digest,
                policy_version=decision.policy_version,
                revalidated_state_revision=snapshot.state_revision,
                policy_revalidated=True,
            )
        except ConfirmationError as error:
            await self.audit.append(
                "confirmation.rejected",
                actor_type=ActorType.POLICY,
                payload={"error_code": error.code.value},
                request_id=action.request_id,
                action_id=action.action_id,
                device_id=action.device_id,
            )
            raise CommandServiceError(error.code.value, str(error), status_code=409) from error
        await self.audit.append(
            "confirmation.consumed",
            actor_type=ActorType.USER,
            payload={"state_revision": snapshot.state_revision},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        capability = self.registry.get(action.capability_id)
        binding = self.registry.binding_for(action.device_id, action.capability_id)
        result = await self.execution.execute(
            action,
            capability,
            binding,
            confirmation_validated=True,
            policy_revalidated=True,
            expected_state_revision=snapshot.state_revision,
        )
        self._results[action.action_id] = result
        message = await self.provider.summarize(self._command_for_action(action), action, result)
        self._remember_turn(action.session_id, "assistant", message)
        return self._response(action, message=message, result=result)

    async def cancel_action(
        self, action_id: UUID, reason: str = "user cancellation"
    ) -> CommandResponse:
        """Request cancellation ahead of queued normal actions."""

        action = await self.actions.get(action_id)
        if action is None:
            raise CommandServiceError(
                "ACTION_NOT_FOUND", "Action을 찾을 수 없습니다.", status_code=404
            )
        accepted = await self.execution.cancel(action, reason)
        await self.audit.append(
            "action.cancel_requested",
            actor_type=ActorType.USER,
            payload={"accepted": accepted, "reason": reason},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        if not accepted:
            raise CommandServiceError(
                "ACTION_NOT_CANCELLABLE", "Action을 취소할 수 없습니다.", status_code=409
            )
        return self._response(action, message="취소 요청을 전달했습니다.")

    async def direct_safety_command(
        self,
        *,
        device_id: str,
        emergency: bool,
        idempotency_key: str | None = None,
    ) -> CommandResponse:
        """Invoke the same local safety path used by recognized stop utterances."""

        return await self.text_command(
            device_id=device_id,
            text="비상 정지" if emergency else "멈춰",
            idempotency_key=idempotency_key or f"safety-{uuid4()}",
        )

    async def action_response(self, action_id: UUID) -> CommandResponse:
        action = await self.actions.get(action_id)
        if action is None:
            raise CommandServiceError(
                "ACTION_NOT_FOUND", "Action을 찾을 수 없습니다.", status_code=404
            )
        return self._response(
            action,
            message=action.error_message or _status_message(action.status),
            result=self._results.get(action.action_id),
        )

    async def _planned_command(self, command: CommandEnvelope) -> CommandResponse:
        snapshot = await self.execution.snapshot(command.device_id)
        context = SessionContext(turns=list(self._session_turns[command.session_id][-5:]))
        self._remember_turn(command.session_id, "user", command.normalized_text)
        outcome = await self.provider.plan(
            command,
            snapshot,
            self.registry.tool_definitions(device_id=command.device_id),
            context,
        )
        if isinstance(outcome, ClarificationOutcome):
            self._remember_turn(command.session_id, "assistant", outcome.message)
            return CommandResponse(
                request_id=command.request_id,
                status="CLARIFICATION_REQUIRED",
                message=outcome.message,
            )
        if isinstance(outcome, NoActionOutcome):
            self._remember_turn(command.session_id, "assistant", outcome.message)
            return CommandResponse(
                request_id=command.request_id, status="NO_ACTION", message=outcome.message
            )
        if isinstance(outcome, ProviderErrorOutcome):
            raise CommandServiceError(outcome.error_code, outcome.detail, status_code=503)
        if isinstance(outcome, RejectedOutcome):
            await self.audit.append(
                "planner.rejected",
                actor_type=ActorType.AGENT,
                payload={"error_code": outcome.error_code, "reason": outcome.reason},
                request_id=command.request_id,
                device_id=command.device_id,
            )
            return CommandResponse(
                request_id=command.request_id, status="REJECTED", message=outcome.reason
            )
        if not isinstance(outcome, ToolCallOutcome):
            raise CommandServiceError(
                "INVALID_PLANNER_OUTCOME", "Planner 결과를 처리할 수 없습니다."
            )
        try:
            capability = self.registry.get_by_tool_name(outcome.tool_name)
            validated = self.registry.validate_arguments(
                capability.capability_id, outcome.arguments
            )
            binding = self.registry.binding_for(command.device_id, capability.capability_id)
        except (KeyError, RegistryValidationError) as error:
            raise CommandServiceError("INVALID_TOOL_CALL", str(error)) from error
        action = ActionRecord(
            request_id=command.request_id,
            session_id=command.session_id,
            device_id=command.device_id,
            capability_id=capability.capability_id,
            tool_name=capability.tool_name,
            validated_arguments=validated,
            arguments_digest=arguments_digest(validated),
            risk_level=capability.spec.risk_level,
            confirmation_policy=capability.spec.policy.confirmation,
            prompt_version=self.prompt_version,
            model_name=outcome.model_name,
            provider_name=self.provider.name,
        )
        await self._transition(action, ActionStatus.PLANNING)
        await self._transition(action, ActionStatus.VALIDATING)
        active = await self.execution.active_action_ids(command.device_id)
        decision = self.policy.evaluate(
            capability.capability_id,
            validated,
            snapshot,
            device_id=command.device_id,
            context=PolicyContext(active_action_ids=active),
        )
        action.policy_decision = decision
        action.state_revision_before = snapshot.state_revision
        await self.actions.add(action)
        await self.audit.append(
            "policy.decision",
            actor_type=ActorType.POLICY,
            payload=decision.model_dump(mode="json"),
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )
        if decision.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION:
            await self._transition(action, ActionStatus.AWAITING_CONFIRMATION)
            await self.actions.save(action)
            challenge = await self.confirmation.issue(
                action_id=action.action_id,
                device_id=action.device_id,
                capability_id=action.capability_id,
                arguments_digest=action.arguments_digest,
                policy_version=decision.policy_version,
                state_revision=snapshot.state_revision,
                summary=_confirmation_summary(action),
            )
            await self.audit.append(
                "confirmation.required",
                actor_type=ActorType.POLICY,
                payload={
                    "expires_at": challenge.expires_at,
                    "action_digest": challenge.action_digest,
                },
                request_id=action.request_id,
                action_id=action.action_id,
                device_id=action.device_id,
            )
            return self._response(
                action,
                message=f"{_confirmation_summary(action)} 작업에는 확인이 필요합니다.",
                confirmation=challenge,
            )
        if decision.decision is not PolicyDecisionKind.ALLOW:
            await self._transition(action, ActionStatus.REJECTED)
            action.error_code = ErrorCode.POLICY_DENIED
            action.error_message = decision.human_readable_reason
            await self.actions.save(action)
            return self._response(action, message=decision.human_readable_reason)
        result = await self.execution.execute(
            action,
            capability,
            binding,
            expected_state_revision=snapshot.state_revision,
        )
        self._results[action.action_id] = result
        message = await self.provider.summarize(command, action, result)
        self._remember_turn(command.session_id, "assistant", message)
        return self._response(action, message=message, result=result)

    async def _safety_fast_path(
        self, command: CommandEnvelope, intent: FastPathIntent
    ) -> CommandResponse:
        emergency = intent is FastPathIntent.EMERGENCY_STOP
        action = ActionRecord(
            request_id=command.request_id,
            session_id=command.session_id,
            device_id=command.device_id,
            capability_id="safety.emergency_stop" if emergency else "device.stop_all",
            tool_name="local_emergency_stop" if emergency else "local_stop_all",
            validated_arguments={},
            arguments_digest=arguments_digest({}),
            risk_level=RiskLevel.HAZARDOUS if emergency else RiskLevel.LOW_RISK,
            confirmation_policy=(
                ConfirmationPolicy.EXTERNAL_ONLY if emergency else ConfirmationPolicy.NEVER
            ),
            prompt_version="local-fast-path-v1",
            model_name="none",
            provider_name="local-rule-matcher",
        )
        for status in (
            ActionStatus.VALIDATING,
            ActionStatus.QUEUED,
            ActionStatus.EXECUTING,
        ):
            await self._transition(action, status)
        await self.actions.add(action)
        if emergency:
            result = await self.safety.emergency_stop(
                command.device_id, "recognized emergency-stop phrase"
            )
        else:
            result = await self.safety.stop_all(command.device_id, "recognized stop phrase")
        if result.success:
            await self._transition(action, ActionStatus.SUCCEEDED)
        else:
            await self._transition(action, ActionStatus.FAILED)
            action.error_code = ErrorCode.EXECUTION_FAILED
            action.error_message = result.message
        await self.actions.save(action)
        await self.audit.append(
            "safety.emergency_stop" if emergency else "safety.stop",
            actor_type=ActorType.SAFETY,
            payload={
                "success": result.success,
                "estop_latched": result.estop_latched,
                "stopped_action_ids": [str(item) for item in result.stopped_action_ids],
            },
            request_id=command.request_id,
            action_id=action.action_id,
            device_id=command.device_id,
        )
        message = (
            "비상 정지를 실행하고 E-Stop을 latch했습니다."
            if emergency
            else "모든 동작을 중지했습니다."
        )
        return self._response(
            action,
            message=message,
            result={"success": result.success, "estop_latched": result.estop_latched},
        )

    async def _idempotent_response(
        self,
        key: str,
        *,
        device_id: str,
        text: str,
        locale: str,
        source: CommandSource,
        session_id: UUID | None,
    ) -> CommandResponse | None:
        command = await self.commands.find_by_idempotency_key(key)
        if command is None:
            return None
        self._validate_idempotency_binding(
            command,
            device_id=device_id,
            text=text,
            locale=locale,
            source=source,
            session_id=session_id,
        )
        cached = self._responses.get(key)
        if cached is not None:
            return cached.model_copy(update={"idempotent_replay": True, "confirmation": None})
        action = await self.actions.get_by_request_id(UUID(command.request_id))
        if action is None:
            return CommandResponse(
                request_id=UUID(command.request_id),
                status="ALREADY_RECEIVED",
                message="동일한 요청이 이미 접수되었습니다.",
                idempotent_replay=True,
            )
        response = self._response(
            action,
            message=_status_message(action.status),
            result=self._results.get(action.action_id),
        )
        response.idempotent_replay = True
        response.confirmation = None
        return response

    @staticmethod
    def _validate_idempotency_binding(
        command: CommandRequestRow,
        *,
        device_id: str,
        text: str,
        locale: str,
        source: CommandSource,
        session_id: UUID | None,
    ) -> None:
        matches = (
            command.device_id == device_id
            and command.raw_text == text
            and command.locale == locale
            and command.source == source.value
            and (session_id is None or command.session_id == str(session_id))
        )
        if not matches:
            raise CommandServiceError(
                "IDEMPOTENCY_KEY_CONFLICT",
                "동일한 idempotency key가 다른 요청에 사용되었습니다.",
                status_code=409,
            )

    async def _save_action(self, action: ActionRecord, *, actor: ActorType) -> None:
        await self.actions.save(action)
        await self.audit.append(
            "action.status_changed",
            actor_type=actor,
            payload={"status": action.status.value, "error_code": action.error_code},
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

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
            event = error.event
            await self.audit.append(
                event.event_type,
                actor_type=ActorType.SYSTEM,
                payload={
                    "from_status": event.from_status.value,
                    "to_status": event.to_status.value,
                    "reason": event.reason,
                },
                request_id=action.request_id,
                action_id=action.action_id,
                device_id=action.device_id,
            )
            raise

    def _response(
        self,
        action: ActionRecord,
        *,
        message: str,
        confirmation: ConfirmationChallenge | None = None,
        result: ExecutionResult | dict[str, object] | None = None,
    ) -> CommandResponse:
        return CommandResponse(
            request_id=action.request_id,
            action_id=action.action_id,
            status=action.status.value,
            message=message,
            requires_confirmation=action.status is ActionStatus.AWAITING_CONFIRMATION,
            confirmation=confirmation,
            capability_id=action.capability_id,
            validated_arguments=action.validated_arguments,
            risk_level=action.risk_level,
            policy_decision=action.policy_decision,
            result=result,
        )

    def _remember_turn(
        self, session_id: UUID, role: Literal["user", "assistant"], text: str
    ) -> None:
        turns = self._session_turns[session_id]
        turns.append(SessionTurn(role=role, text=text[:4_000]))
        while len(turns) > 5 or sum(len(turn.text) for turn in turns) > 8_000:
            turns.pop(0)

    @staticmethod
    def _command_for_action(action: ActionRecord) -> CommandEnvelope:
        return CommandEnvelope(
            request_id=action.request_id,
            session_id=action.session_id,
            device_id=action.device_id,
            source=CommandSource.TEXT,
            raw_text="confirmed action",
            normalized_text="confirmed action",
            idempotency_key=f"confirmation-{action.action_id}",
        )


def _confirmation_summary(action: ActionRecord) -> str:
    rendered = ", ".join(
        f"{key}={value}" for key, value in sorted(action.validated_arguments.items())
    )
    suffix = f" ({rendered})" if rendered else ""
    return f"{action.device_id}에서 {action.capability_id}{suffix}"


def _status_message(status: ActionStatus) -> str:
    messages = {
        ActionStatus.AWAITING_CONFIRMATION: "확인 토큰은 최초 응답에서만 제공됩니다.",
        ActionStatus.SUCCEEDED: "작업이 성공했습니다.",
        ActionStatus.REJECTED: "정책에 의해 거부되었습니다.",
        ActionStatus.FAILED: "작업이 실패했습니다.",
        ActionStatus.CANCELLED: "작업이 취소되었습니다.",
        ActionStatus.ABORTED: "안전 정지로 작업이 중단되었습니다.",
    }
    return messages.get(status, f"현재 상태: {status.value}")
