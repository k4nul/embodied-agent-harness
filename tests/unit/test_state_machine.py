from __future__ import annotations

from uuid import uuid4

import pytest

from eah.domain import (
    ActionRecord,
    ActionStateMachine,
    ActionStatus,
    ConfirmationPolicy,
    InvalidActionTransition,
    RiskLevel,
    arguments_digest,
    validate_transition,
)


def make_action(status: ActionStatus = ActionStatus.RECEIVED) -> ActionRecord:
    arguments = {"angle_deg": 45.0}
    return ActionRecord(
        request_id=uuid4(),
        session_id=uuid4(),
        device_id="sim-01",
        capability_id="device.set_servo_angle",
        tool_name="device_set_servo_angle",
        validated_arguments=arguments,
        arguments_digest=arguments_digest(arguments),
        risk_level=RiskLevel.MOTION,
        confirmation_policy=ConfirmationPolicy.ALWAYS,
        status=status,
        prompt_version="agent-v1",
        model_name="mock",
        provider_name="mock",
    )


def test_normal_verified_lifecycle() -> None:
    action = make_action()
    machine = ActionStateMachine()

    machine.transition(action, ActionStatus.PLANNING)
    machine.transition(action, ActionStatus.VALIDATING)
    machine.transition(action, ActionStatus.AWAITING_CONFIRMATION)
    machine.transition(
        action,
        ActionStatus.QUEUED,
        confirmation_validated=True,
        policy_revalidated=True,
    )
    machine.transition(action, ActionStatus.EXECUTING)
    machine.transition(action, ActionStatus.VERIFYING)
    machine.transition(action, ActionStatus.SUCCEEDED)

    assert action.status is ActionStatus.SUCCEEDED
    assert action.execution_started_at is not None
    assert action.execution_finished_at is not None


def test_confirmation_transition_requires_confirmation_and_revalidation() -> None:
    action = make_action(ActionStatus.AWAITING_CONFIRMATION)
    events = []
    machine = ActionStateMachine(events.append)

    with pytest.raises(InvalidActionTransition, match="confirmation"):
        machine.transition(action, ActionStatus.EXECUTING)

    assert events[0].event_type == "action.invalid_transition"
    assert action.status is ActionStatus.AWAITING_CONFIRMATION


def test_verification_cannot_be_skipped() -> None:
    action = make_action(ActionStatus.EXECUTING)

    with pytest.raises(InvalidActionTransition, match="VERIFYING"):
        ActionStateMachine().transition(action, ActionStatus.SUCCEEDED, verification_required=True)


def test_stateless_transition_validator() -> None:
    validate_transition(ActionStatus.RECEIVED, ActionStatus.PLANNING)
    with pytest.raises(InvalidActionTransition):
        validate_transition(ActionStatus.SUCCEEDED, ActionStatus.EXECUTING)


@pytest.mark.parametrize(
    "terminal",
    [
        ActionStatus.SUCCEEDED,
        ActionStatus.REJECTED,
        ActionStatus.FAILED,
        ActionStatus.CANCELLED,
        ActionStatus.ABORTED,
    ],
)
def test_terminal_state_cannot_restart(terminal: ActionStatus) -> None:
    with pytest.raises(InvalidActionTransition):
        ActionStateMachine().transition(make_action(terminal), ActionStatus.EXECUTING)


def test_cancellation_lifecycle() -> None:
    action = make_action(ActionStatus.EXECUTING)
    machine = ActionStateMachine()

    machine.transition(action, ActionStatus.CANCELLING)
    machine.transition(action, ActionStatus.CANCELLED)

    assert action.status is ActionStatus.CANCELLED


@pytest.mark.parametrize(
    "active",
    [
        ActionStatus.RECEIVED,
        ActionStatus.PLANNING,
        ActionStatus.VALIDATING,
        ActionStatus.AWAITING_CONFIRMATION,
        ActionStatus.QUEUED,
        ActionStatus.EXECUTING,
        ActionStatus.VERIFYING,
        ActionStatus.CANCELLING,
    ],
)
def test_emergency_abort_from_active_state(active: ActionStatus) -> None:
    action = make_action(active)
    machine = ActionStateMachine()

    machine.transition(action, ActionStatus.ABORTING)
    machine.transition(action, ActionStatus.ABORTED)

    assert action.status is ActionStatus.ABORTED
