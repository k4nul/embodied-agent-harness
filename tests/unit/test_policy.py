from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from eah.capabilities import CapabilityRegistry
from eah.domain import (
    ConfirmationPolicy,
    DeviceSnapshot,
    DistanceSensorState,
    PolicyDecisionKind,
    RiskLevel,
    ServoState,
)
from eah.policy import PolicyConfig, PolicyContext, PolicyEngine

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def registry() -> CapabilityRegistry:
    return CapabilityRegistry.load(PROJECT_ROOT / "capabilities", PROJECT_ROOT / "devices")


def snapshot(**updates: object) -> DeviceSnapshot:
    values: dict[str, object] = {
        "device_id": "sim-01",
        "online": True,
        "controller_ready": True,
        "estop_latched": False,
        "state_revision": 1,
    }
    values.update(updates)
    return DeviceSnapshot.model_validate(values)


def test_read_only_and_low_risk_are_allowed(registry: CapabilityRegistry) -> None:
    engine = PolicyEngine(registry)

    read = engine.evaluate("device.get_state", {}, snapshot())
    low = engine.evaluate("device.set_led", {"state": True}, snapshot())

    assert read.decision is PolicyDecisionKind.ALLOW
    assert low.decision is PolicyDecisionKind.ALLOW


def test_motion_requires_confirmation_then_allows(registry: CapabilityRegistry) -> None:
    engine = PolicyEngine(registry)

    before = engine.evaluate("device.set_servo_angle", {"angle_deg": 45}, snapshot())
    after = engine.evaluate(
        "device.set_servo_angle",
        {"angle_deg": 45},
        snapshot(),
        context=PolicyContext(confirmation_valid=True),
    )

    assert before.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION
    assert after.decision is PolicyDecisionKind.ALLOW


def test_hazardous_capability_is_never_api_approved(registry: CapabilityRegistry) -> None:
    hazardous = registry.get("device.set_servo_angle").model_copy(deep=True)
    hazardous.spec.risk_level = RiskLevel.HAZARDOUS
    modified = CapabilityRegistry(
        {
            **{item.capability_id: item for item in registry.capabilities},
            hazardous.capability_id: hazardous,
        },
        {item.device_id: item for item in registry.devices},
    )

    decision = PolicyEngine(modified).evaluate(
        "device.set_servo_angle",
        {"angle_deg": 45},
        snapshot(),
        context=PolicyContext(confirmation_valid=True),
    )

    assert decision.decision is PolicyDecisionKind.REQUIRE_EXTERNAL_APPROVAL


@pytest.mark.parametrize(
    ("state_updates", "capability", "arguments", "rule"),
    [
        ({"online": False}, "device.set_servo_angle", {"angle_deg": 45}, "online"),
        ({"estop_latched": True}, "device.set_servo_angle", {"angle_deg": 45}, "estop"),
        (
            {"servo": ServoState(angle_deg=90, healthy=False)},
            "device.set_servo_angle",
            {"angle_deg": 45},
            "servo_healthy",
        ),
        (
            {"distance_sensor": DistanceSensorState(distance_m=1.2, healthy=False)},
            "device.read_distance",
            {},
            "distance_sensor_healthy",
        ),
        ({"obstacle_clear": False}, "device.set_servo_angle", {"angle_deg": 45}, "obstacle"),
    ],
)
def test_unsafe_state_is_denied(
    registry: CapabilityRegistry,
    state_updates: dict[str, object],
    capability: str,
    arguments: dict[str, object],
    rule: str,
) -> None:
    decision = PolicyEngine(registry).evaluate(capability, arguments, snapshot(**state_updates))

    assert decision.decision is PolicyDecisionKind.DENY
    assert rule in " ".join(decision.rule_ids).lower()


def test_out_of_range_argument_is_denied(registry: CapabilityRegistry) -> None:
    decision = PolicyEngine(registry).evaluate(
        "device.set_servo_angle", {"angle_deg": 999}, snapshot()
    )

    assert decision.decision is PolicyDecisionKind.DENY
    assert "arguments.schema_and_range" in decision.rule_ids


def test_extra_argument_is_denied(registry: CapabilityRegistry) -> None:
    decision = PolicyEngine(registry).evaluate(
        "device.set_led", {"state": True, "command": "; rm -rf /"}, snapshot()
    )

    assert decision.decision is PolicyDecisionKind.DENY


def test_forced_confirmation_override(registry: CapabilityRegistry) -> None:
    engine = PolicyEngine(
        registry,
        PolicyConfig(force_confirmation_capabilities={"device.set_led"}),
    )

    decision = engine.evaluate("device.set_led", {"state": True}, snapshot())

    assert decision.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION


def test_disabled_capability_and_device_are_denied(registry: CapabilityRegistry) -> None:
    disabled_capability = PolicyEngine(
        registry,
        PolicyConfig(disabled_capabilities={"device.get_state"}),
    ).evaluate("device.get_state", {}, snapshot())
    disabled_device = PolicyEngine(registry).evaluate(
        "device.get_state",
        {},
        snapshot(device_id="serial-example-01"),
    )

    assert disabled_capability.decision is PolicyDecisionKind.DENY
    assert "deployment.capability_enabled" in disabled_capability.rule_ids
    assert disabled_device.decision is PolicyDecisionKind.DENY
    assert "deployment.device_enabled" in disabled_device.rule_ids


def test_snapshot_identity_must_match_selected_device(registry: CapabilityRegistry) -> None:
    decision = PolicyEngine(registry).evaluate(
        "device.get_state", {}, snapshot(device_id="attacker-device"), device_id="sim-01"
    )

    assert decision.decision is PolicyDecisionKind.DENY
    assert "state.device_identity" in decision.rule_ids


def test_motion_default_and_conditional_confirmation_branches(
    registry: CapabilityRegistry,
) -> None:
    motion = registry.get("device.set_servo_angle").model_copy(deep=True)
    motion.spec.policy.confirmation = ConfirmationPolicy.NEVER
    conditional = registry.get("device.set_led").model_copy(deep=True)
    conditional.spec.policy.confirmation = ConfirmationPolicy.CONDITIONAL
    modified = CapabilityRegistry(
        {
            **{item.capability_id: item for item in registry.capabilities},
            motion.capability_id: motion,
            conditional.capability_id: conditional,
        },
        {item.device_id: item for item in registry.devices},
    )

    motion_decision = PolicyEngine(modified).evaluate(
        "device.set_servo_angle", {"angle_deg": 45}, snapshot()
    )
    conditional_decision = PolicyEngine(
        modified,
        PolicyConfig(conditional_confirmation_capabilities={"device.set_led"}),
    ).evaluate("device.set_led", {"state": True}, snapshot())

    assert motion_decision.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION
    assert conditional_decision.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION


def test_manifest_always_confirmation_cannot_be_disabled_by_deployment_config(
    registry: CapabilityRegistry,
) -> None:
    engine = PolicyEngine(registry, PolicyConfig(allow_motion_without_confirmation=True))

    decision = engine.evaluate("device.set_servo_angle", {"angle_deg": 45}, snapshot())

    assert decision.decision is PolicyDecisionKind.REQUIRE_CONFIRMATION


def test_state_revision_guard_forces_fresh_revalidation(
    registry: CapabilityRegistry,
) -> None:
    decision = PolicyEngine(registry).evaluate(
        "device.set_servo_angle",
        {"angle_deg": 45},
        snapshot(state_revision=2),
        context=PolicyContext(
            confirmation_valid=True,
            expected_state_revision=1,
        ),
    )

    assert decision.decision is PolicyDecisionKind.DENY
    assert "state.revision_current" in decision.rule_ids


def test_active_action_serializes_normal_actions_but_not_stop(
    registry: CapabilityRegistry,
) -> None:
    context = PolicyContext(active_action_ids=[uuid4()])

    normal = PolicyEngine(registry).evaluate(
        "device.set_led", {"state": True}, snapshot(), context=context
    )
    stop = PolicyEngine(registry).evaluate("device.stop_all", {}, snapshot(), context=context)

    assert normal.decision is PolicyDecisionKind.DENY
    assert stop.decision is PolicyDecisionKind.ALLOW


def test_duplicate_idempotency_and_non_idempotent_retry_are_denied(
    registry: CapabilityRegistry,
) -> None:
    duplicate = PolicyEngine(registry).evaluate(
        "device.get_state",
        {},
        snapshot(),
        context=PolicyContext(duplicate_idempotency_key=True),
    )
    non_idempotent = registry.get("device.set_led").model_copy(deep=True)
    non_idempotent.spec.execution.idempotent = False
    modified = CapabilityRegistry(
        {
            **{item.capability_id: item for item in registry.capabilities},
            non_idempotent.capability_id: non_idempotent,
        },
        {item.device_id: item for item in registry.devices},
    )
    retry = PolicyEngine(modified).evaluate(
        "device.set_led",
        {"state": True},
        snapshot(),
        context=PolicyContext(retry_attempt=1),
    )

    assert duplicate.decision is PolicyDecisionKind.DENY
    assert retry.decision is PolicyDecisionKind.DENY


def test_unknown_capability_and_missing_binding_are_denied(
    registry: CapabilityRegistry,
) -> None:
    unknown = PolicyEngine(registry).evaluate("fake.shell", {}, snapshot())
    missing = PolicyEngine(registry).evaluate(
        "system.run_diagnostics", {}, snapshot(device_id="serial-example-01")
    )

    assert unknown.decision is PolicyDecisionKind.DENY
    assert missing.decision is PolicyDecisionKind.DENY
