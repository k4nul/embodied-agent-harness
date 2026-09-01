"""Safety control paths that never call an AI provider or wait on normal action locks."""

from __future__ import annotations

from eah.adapters.base import StopResult
from eah.runtime.supervisor import ExecutionSupervisor


class SafetySupervisor:
    """Out-of-band stop facade used by fast-path commands and explicit endpoints."""

    def __init__(self, execution: ExecutionSupervisor) -> None:
        self._execution = execution

    async def stop_all(self, device_id: str, reason: str = "local stop") -> StopResult:
        """Stop current work without latching E-Stop."""

        return await self._execution.stop_all(device_id, reason)

    async def emergency_stop(
        self, device_id: str, reason: str = "local emergency stop"
    ) -> StopResult:
        """Stop current work and latch E-Stop immediately."""

        return await self._execution.emergency_stop(device_id, reason)
