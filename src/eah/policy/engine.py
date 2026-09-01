"""Deterministic local policy engine."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from eah.capabilities import CapabilityRegistry, RegistryValidationError
from eah.domain import (
    ConfirmationPolicy,
    DeviceSnapshot,
    PolicyDecision,
    PolicyDecisionKind,
    RiskLevel,
    arguments_digest,
    utc_now,
)

from .preconditions import evaluate_precondition


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_version: str = Field(default="eah-policy-v1", min_length=1, max_length=64)
    allow_motion_without_confirmation: bool = False
    force_confirmation_capabilities: set[str] = Field(default_factory=set)
    conditional_confirmation_capabilities: set[str] = Field(default_factory=set)
    disabled_capabilities: set[str] = Field(default_factory=set)


class PolicyContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_valid: bool = False
    active_action_ids: list[UUID] = Field(default_factory=list)
    duplicate_idempotency_key: bool = False
    retry_attempt: int = Field(default=0, ge=0)
    expected_state_revision: int | None = Field(default=None, ge=0)


class PolicyEngine:
    """Evaluate trusted manifests, current state, and deployment policy."""

    def __init__(self, registry: CapabilityRegistry, config: PolicyConfig | None = None) -> None:
        self.registry = registry
        self.config = config or PolicyConfig()

    def _decision(
        self,
        *,
        kind: PolicyDecisionKind,
        capability_id: str,
        snapshot: DeviceSnapshot,
        digest: str,
        rules: list[str],
        reason: str,
    ) -> PolicyDecision:
        return PolicyDecision(
            decision=kind,
            rule_ids=rules,
            human_readable_reason=reason,
            evaluated_at=utc_now(),
            policy_version=self.config.policy_version,
            state_snapshot_id=snapshot.snapshot_id,
            capability_id=capability_id,
            arguments_digest=digest,
        )

    def evaluate(
        self,
        capability_id: str,
        arguments: object,
        snapshot: DeviceSnapshot,
        *,
        device_id: str | None = None,
        context: PolicyContext | None = None,
    ) -> PolicyDecision:
        context = context or PolicyContext()
        safe_arguments = arguments if isinstance(arguments, dict) else {"_invalid": arguments}
        digest = arguments_digest(safe_arguments)
        rules: list[str] = []
        target_device_id = device_id or snapshot.device_id

        try:
            capability = self.registry.get(capability_id)
        except KeyError:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=["registry.capability_known"],
                reason="The requested capability is not registered.",
            )

        if capability_id in self.config.disabled_capabilities or not capability.spec.enabled:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=["deployment.capability_enabled"],
                reason="The capability is disabled by trusted deployment policy.",
            )
        rules.append("deployment.capability_enabled")

        try:
            device = self.registry.get_device(target_device_id)
            self.registry.binding_for(target_device_id, capability_id)
        except KeyError:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "registry.device_binding"],
                reason="The selected device has no trusted binding for this capability.",
            )
        if not device.spec.enabled or not device.spec.adapter.enabled:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "deployment.device_enabled"],
                reason="The selected device is disabled.",
            )
        if snapshot.device_id != target_device_id:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "state.device_identity"],
                reason="The state snapshot belongs to a different device.",
            )
        rules.extend(["registry.device_binding", "state.device_identity"])

        try:
            validated_arguments = self.registry.validate_arguments(capability_id, arguments)
        except RegistryValidationError as error:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "arguments.schema_and_range"],
                reason=str(error),
            )
        digest = arguments_digest(validated_arguments)
        rules.append("arguments.schema_and_range")

        if context.duplicate_idempotency_key:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "action.idempotency_duplicate"],
                reason="This idempotency key already refers to an existing action.",
            )
        rules.append("action.idempotency_unique")

        if context.retry_attempt and not capability.spec.execution.idempotent:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "action.retry_idempotent_only"],
                reason="Automatic retries are forbidden for non-idempotent capabilities.",
            )
        rules.append("action.retry_idempotent_only")

        is_priority_stop = capability_id == "device.stop_all"
        if context.active_action_ids and not is_priority_stop:
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "action.per_device_serialization"],
                reason="Another action is active for this device.",
            )
        rules.append("action.per_device_serialization")

        if (
            context.expected_state_revision is not None
            and snapshot.state_revision != context.expected_state_revision
        ):
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "state.revision_current"],
                reason="Device state changed; policy must be evaluated against a fresh snapshot.",
            )
        rules.append("state.revision_current")

        # stop_all is a priority safety control and must not be blocked by stale/offline state.
        if not is_priority_stop:
            if not snapshot.online:
                return self._decision(
                    kind=PolicyDecisionKind.DENY,
                    capability_id=capability_id,
                    snapshot=snapshot,
                    digest=digest,
                    rules=[*rules, "state.device_online"],
                    reason="The device is offline.",
                )
            rules.append("state.device_online")
            if capability.spec.risk_level is not RiskLevel.READ_ONLY and snapshot.estop_latched:
                return self._decision(
                    kind=PolicyDecisionKind.DENY,
                    capability_id=capability_id,
                    snapshot=snapshot,
                    digest=digest,
                    rules=[*rules, "safety.estop_released"],
                    reason="State-changing actions are forbidden while E-Stop is latched.",
                )
            rules.append("safety.estop_released")

        failed_preconditions = []
        for precondition_id in capability.spec.policy.preconditions:
            result = evaluate_precondition(precondition_id, snapshot)
            if result.satisfied:
                rules.append(f"precondition.{precondition_id}")
            else:
                failed_preconditions.append(result)
        if failed_preconditions:
            names = ", ".join(item.precondition_id for item in failed_preconditions)
            return self._decision(
                kind=PolicyDecisionKind.DENY,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[
                    *rules,
                    *(f"precondition.{item.precondition_id}" for item in failed_preconditions),
                ],
                reason=f"Required preconditions are not satisfied: {names}.",
            )

        confirmation_policy = capability.spec.policy.confirmation
        if (
            capability.spec.risk_level is RiskLevel.HAZARDOUS
            or confirmation_policy is ConfirmationPolicy.EXTERNAL_ONLY
        ):
            return self._decision(
                kind=PolicyDecisionKind.REQUIRE_EXTERNAL_APPROVAL,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "risk.external_approval_only"],
                reason="Hazardous capabilities require an external approval interface.",
            )

        requires_confirmation = capability_id in self.config.force_confirmation_capabilities
        if confirmation_policy is ConfirmationPolicy.ALWAYS:
            requires_confirmation = True
        elif (
            capability.spec.risk_level is RiskLevel.MOTION
            and not self.config.allow_motion_without_confirmation
        ):
            requires_confirmation = True
        elif confirmation_policy is ConfirmationPolicy.CONDITIONAL:
            requires_confirmation = requires_confirmation or (
                capability_id in self.config.conditional_confirmation_capabilities
            )

        if requires_confirmation and not context.confirmation_valid:
            return self._decision(
                kind=PolicyDecisionKind.REQUIRE_CONFIRMATION,
                capability_id=capability_id,
                snapshot=snapshot,
                digest=digest,
                rules=[*rules, "confirmation.required"],
                reason="User confirmation is required before execution.",
            )

        return self._decision(
            kind=PolicyDecisionKind.ALLOW,
            capability_id=capability_id,
            snapshot=snapshot,
            digest=digest,
            rules=[*rules, "policy.allow"],
            reason="All deterministic policy checks passed.",
        )
