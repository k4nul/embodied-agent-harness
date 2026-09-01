"""AI provider contract."""

from __future__ import annotations

from typing import Protocol

from eah.agent.models import PlannerOutcome
from eah.domain import (
    ActionRecord,
    CommandEnvelope,
    DeviceSnapshot,
    ExecutionResult,
    SessionContext,
    ToolDefinition,
)


class AIProvider(Protocol):
    """Select one high-level tool, or return a non-executing outcome."""

    @property
    def name(self) -> str:
        """Stable provider identifier for action and audit records."""
        ...

    @property
    def model_name(self) -> str:
        """Configured model identifier, never assumed by callers."""
        ...

    async def plan(
        self,
        command: CommandEnvelope,
        device_snapshot: DeviceSnapshot,
        tools: list[ToolDefinition],
        session_context: SessionContext,
    ) -> PlannerOutcome:
        """Interpret a command without executing a tool."""
        ...

    async def summarize(
        self,
        command: CommandEnvelope,
        action: ActionRecord,
        result: ExecutionResult,
    ) -> str:
        """Summarize an already-recorded result with all tools disabled."""
        ...
