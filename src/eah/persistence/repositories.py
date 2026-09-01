"""Small typed repositories used at domain/persistence boundaries."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from eah.domain import (
    ACTIVE_ACTION_STATUSES,
    ActionRecord,
    CommandEnvelope,
    ConfirmationPolicy,
    ErrorCode,
    PolicyDecision,
    RiskLevel,
    VerificationResult,
)

from .database import Database
from .models import ActionRow, CommandRequestRow, SessionRow


def _action_to_row(action: ActionRecord) -> ActionRow:
    return ActionRow(
        action_id=str(action.action_id),
        request_id=str(action.request_id),
        session_id=str(action.session_id),
        device_id=action.device_id,
        capability_id=action.capability_id,
        tool_name=action.tool_name,
        validated_arguments=action.validated_arguments,
        arguments_digest=action.arguments_digest,
        risk_level=action.risk_level.value,
        confirmation_policy=action.confirmation_policy.value,
        status=action.status.value,
        policy_decision=(
            action.policy_decision.model_dump(mode="json")
            if action.policy_decision is not None
            else None
        ),
        prompt_version=action.prompt_version,
        model_name=action.model_name,
        provider_name=action.provider_name,
        state_revision_before=action.state_revision_before,
        state_revision_after=action.state_revision_after,
        execution_started_at=action.execution_started_at,
        execution_finished_at=action.execution_finished_at,
        verification_result=(
            action.verification_result.model_dump(mode="json")
            if action.verification_result is not None
            else None
        ),
        error_code=action.error_code.value if action.error_code is not None else None,
        error_message=action.error_message,
        created_at=action.created_at,
        updated_at=action.updated_at,
    )


def _database_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _row_to_action(row: ActionRow) -> ActionRecord:
    return ActionRecord(
        action_id=UUID(row.action_id),
        request_id=UUID(row.request_id),
        session_id=UUID(row.session_id),
        device_id=row.device_id,
        capability_id=row.capability_id,
        tool_name=row.tool_name,
        validated_arguments=row.validated_arguments,
        arguments_digest=row.arguments_digest,
        risk_level=RiskLevel(row.risk_level),
        confirmation_policy=ConfirmationPolicy(row.confirmation_policy),
        status=row.status,
        policy_decision=(
            PolicyDecision.model_validate(row.policy_decision)
            if row.policy_decision is not None
            else None
        ),
        prompt_version=row.prompt_version,
        model_name=row.model_name,
        provider_name=row.provider_name,
        state_revision_before=row.state_revision_before,
        state_revision_after=row.state_revision_after,
        execution_started_at=_database_datetime(row.execution_started_at),
        execution_finished_at=_database_datetime(row.execution_finished_at),
        verification_result=(
            VerificationResult.model_validate(row.verification_result)
            if row.verification_result is not None
            else None
        ),
        error_code=ErrorCode(row.error_code) if row.error_code is not None else None,
        error_message=row.error_message,
        created_at=_database_datetime(row.created_at),
        updated_at=_database_datetime(row.updated_at),
    )


class CommandRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, command: CommandEnvelope) -> None:
        try:
            async with self._database.session() as session:
                existing_session = await session.get(SessionRow, str(command.session_id))
                if existing_session is None:
                    session.add(
                        SessionRow(
                            session_id=str(command.session_id),
                            locale=command.locale,
                            user_reference=command.user_reference,
                        )
                    )
                session.add(
                    CommandRequestRow(
                        request_id=str(command.request_id),
                        session_id=str(command.session_id),
                        device_id=command.device_id,
                        source=command.source.value,
                        locale=command.locale,
                        raw_text=command.raw_text,
                        normalized_text=command.normalized_text,
                        idempotency_key=command.idempotency_key,
                        user_reference=command.user_reference,
                        received_at=command.received_at,
                    )
                )
        except IntegrityError as error:
            raise DuplicateIdempotencyKeyError(command.idempotency_key) from error

    async def find_by_idempotency_key(self, key: str) -> CommandRequestRow | None:
        async with self._database.session() as session:
            result = await session.execute(
                select(CommandRequestRow).where(CommandRequestRow.idempotency_key == key)
            )
            return result.scalar_one_or_none()


class DuplicateIdempotencyKeyError(RuntimeError):
    """A command idempotency key already exists in the durable store."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__("command idempotency key already exists")


class ActionRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, action: ActionRecord) -> None:
        async with self._database.session() as session:
            session.add(_action_to_row(action))

    async def get(self, action_id: UUID) -> ActionRecord | None:
        async with self._database.session() as session:
            row = await session.get(ActionRow, str(action_id))
            return _row_to_action(row) if row is not None else None

    async def get_by_request_id(self, request_id: UUID) -> ActionRecord | None:
        async with self._database.session() as session:
            result = await session.execute(
                select(ActionRow)
                .where(ActionRow.request_id == str(request_id))
                .order_by(ActionRow.created_at)
                .limit(1)
            )
            row = result.scalar_one_or_none()
            return _row_to_action(row) if row is not None else None

    async def list_active_for_device(self, device_id: str) -> list[ActionRecord]:
        active_values = [status.value for status in ACTIVE_ACTION_STATUSES]
        async with self._database.session() as session:
            result = await session.execute(
                select(ActionRow)
                .where(ActionRow.device_id == device_id, ActionRow.status.in_(active_values))
                .order_by(ActionRow.created_at)
            )
            return [_row_to_action(row) for row in result.scalars()]

    async def count_active_for_device(self, device_id: str) -> int:
        active_values = [status.value for status in ACTIVE_ACTION_STATUSES]
        async with self._database.session() as session:
            result = await session.execute(
                select(func.count())
                .select_from(ActionRow)
                .where(ActionRow.device_id == device_id, ActionRow.status.in_(active_values))
            )
            return int(result.scalar_one())

    async def save(self, action: ActionRecord) -> None:
        async with self._database.session() as session:
            existing = await session.get(ActionRow, str(action.action_id))
            if existing is None:
                session.add(_action_to_row(action))
                return
            replacement = _action_to_row(action)
            for column in ActionRow.__table__.columns:
                if column.name != "action_id":
                    setattr(existing, column.name, getattr(replacement, column.name))
