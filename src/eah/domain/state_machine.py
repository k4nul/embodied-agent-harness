"""Explicit action lifecycle transition table with safety guards."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .enums import TERMINAL_ACTION_STATUSES, ActionStatus
from .models import ActionRecord
from .utils import utc_now

_BASE_TRANSITIONS: dict[ActionStatus, frozenset[ActionStatus]] = {
    ActionStatus.RECEIVED: frozenset(
        {
            ActionStatus.TRANSCRIBING,
            ActionStatus.PLANNING,
            ActionStatus.VALIDATING,
            ActionStatus.REJECTED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
        }
    ),
    ActionStatus.TRANSCRIBING: frozenset(
        {
            ActionStatus.PLANNING,
            ActionStatus.REJECTED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
        }
    ),
    ActionStatus.PLANNING: frozenset(
        {
            ActionStatus.VALIDATING,
            ActionStatus.REJECTED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
        }
    ),
    ActionStatus.VALIDATING: frozenset(
        {
            ActionStatus.AWAITING_CONFIRMATION,
            ActionStatus.QUEUED,
            ActionStatus.REJECTED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
        }
    ),
    ActionStatus.AWAITING_CONFIRMATION: frozenset(
        {
            ActionStatus.VALIDATING,
            ActionStatus.QUEUED,
            ActionStatus.EXECUTING,
            ActionStatus.REJECTED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
            ActionStatus.CANCELLED,
        }
    ),
    ActionStatus.QUEUED: frozenset(
        {
            ActionStatus.EXECUTING,
            ActionStatus.CANCELLING,
            ActionStatus.CANCELLED,
            ActionStatus.FAILED,
        }
    ),
    ActionStatus.EXECUTING: frozenset(
        {
            ActionStatus.VERIFYING,
            ActionStatus.SUCCEEDED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
            ActionStatus.CANCELLED,
        }
    ),
    ActionStatus.VERIFYING: frozenset(
        {
            ActionStatus.SUCCEEDED,
            ActionStatus.FAILED,
            ActionStatus.CANCELLING,
        }
    ),
    ActionStatus.CANCELLING: frozenset({ActionStatus.CANCELLED, ActionStatus.FAILED}),
    ActionStatus.ABORTING: frozenset({ActionStatus.ABORTED}),
    ActionStatus.SUCCEEDED: frozenset(),
    ActionStatus.REJECTED: frozenset(),
    ActionStatus.FAILED: frozenset(),
    ActionStatus.CANCELLED: frozenset(),
    ActionStatus.ABORTED: frozenset(),
}

ACTIVE_ACTION_STATUSES = frozenset(set(ActionStatus) - set(TERMINAL_ACTION_STATUSES))
TRANSITION_TABLE: dict[ActionStatus, frozenset[ActionStatus]] = {
    status: (
        targets | {ActionStatus.ABORTING}
        if status in ACTIVE_ACTION_STATUSES and status is not ActionStatus.ABORTING
        else targets
    )
    for status, targets in _BASE_TRANSITIONS.items()
}


@dataclass(frozen=True, slots=True)
class InvalidTransitionEvent:
    action_id: str
    from_status: ActionStatus
    to_status: ActionStatus
    reason: str
    event_type: str = "action.invalid_transition"


class InvalidActionTransition(RuntimeError):
    def __init__(self, event: InvalidTransitionEvent) -> None:
        self.event = event
        super().__init__(event.reason)


TransitionAuditHook = Callable[[InvalidTransitionEvent], None]


class ActionStateMachine:
    """Validate and apply action transitions without implicit state jumps."""

    def __init__(self, audit_hook: TransitionAuditHook | None = None) -> None:
        self._audit_hook = audit_hook

    def can_transition(
        self,
        current: ActionStatus,
        target: ActionStatus,
        *,
        confirmation_validated: bool = False,
        policy_revalidated: bool = False,
        verification_required: bool = False,
    ) -> bool:
        if target not in TRANSITION_TABLE[current]:
            return False
        if current is ActionStatus.AWAITING_CONFIRMATION and target in {
            ActionStatus.QUEUED,
            ActionStatus.EXECUTING,
        }:
            return confirmation_validated and policy_revalidated
        if (
            current is ActionStatus.EXECUTING
            and target is ActionStatus.SUCCEEDED
            and verification_required
        ):
            return False
        return True

    def transition(
        self,
        action: ActionRecord,
        target: ActionStatus,
        *,
        confirmation_validated: bool = False,
        policy_revalidated: bool = False,
        verification_required: bool = False,
    ) -> ActionRecord:
        current = action.status
        if not self.can_transition(
            current,
            target,
            confirmation_validated=confirmation_validated,
            policy_revalidated=policy_revalidated,
            verification_required=verification_required,
        ):
            reason = f"invalid action transition: {current.value} -> {target.value}"
            if current is ActionStatus.AWAITING_CONFIRMATION and target in {
                ActionStatus.QUEUED,
                ActionStatus.EXECUTING,
            }:
                reason += "; valid confirmation and policy revalidation are required"
            elif (
                current is ActionStatus.EXECUTING
                and target is ActionStatus.SUCCEEDED
                and verification_required
            ):
                reason += "; VERIFYING is required"
            event = InvalidTransitionEvent(
                action_id=str(action.action_id),
                from_status=current,
                to_status=target,
                reason=reason,
            )
            if self._audit_hook is not None:
                self._audit_hook(event)
            raise InvalidActionTransition(event)
        action.status = target
        action.updated_at = utc_now()
        if target is ActionStatus.EXECUTING and action.execution_started_at is None:
            action.execution_started_at = action.updated_at
        if target in TERMINAL_ACTION_STATUSES:
            action.execution_finished_at = action.updated_at
        return action


def validate_transition(
    current: ActionStatus,
    target: ActionStatus,
    *,
    confirmation_validated: bool = False,
    policy_revalidated: bool = False,
    verification_required: bool = False,
) -> None:
    """Stateless convenience validator used by persistence and tests."""

    machine = ActionStateMachine()
    if not machine.can_transition(
        current,
        target,
        confirmation_validated=confirmation_validated,
        policy_revalidated=policy_revalidated,
        verification_required=verification_required,
    ):
        event = InvalidTransitionEvent(
            action_id="unknown",
            from_status=current,
            to_status=target,
            reason=f"invalid action transition: {current.value} -> {target.value}",
        )
        raise InvalidActionTransition(event)
