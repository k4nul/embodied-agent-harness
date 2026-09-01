"""Planner outcomes that can never directly execute arbitrary code."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolCallOutcome(BaseModel):
    """Exactly one registry tool selected with parsed, schema-valid arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["tool_call"] = "tool_call"
    tool_name: str
    arguments: dict[str, object]
    call_id: str
    response_id: str | None = None
    model_name: str


class ClarificationOutcome(BaseModel):
    """The command needs a short user clarification before any execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["clarification"] = "clarification"
    message: str


class NoActionOutcome(BaseModel):
    """The request does not select a capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["no_action"] = "no_action"
    message: str


class RejectedOutcome(BaseModel):
    """A malformed, unavailable, unsafe, or compound plan was rejected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["rejected"] = "rejected"
    reason: str
    error_code: str


class ProviderErrorOutcome(BaseModel):
    """The remote or local planning provider failed without selecting an action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["provider_error"] = "provider_error"
    error_code: str
    detail: str
    retryable: bool = False


type PlannerOutcome = Annotated[
    ToolCallOutcome
    | ClarificationOutcome
    | NoActionOutcome
    | RejectedOutcome
    | ProviderErrorOutcome,
    Field(discriminator="kind"),
]
