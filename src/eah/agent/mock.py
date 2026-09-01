"""Network-free deterministic planner used by tests and the simulator demo."""

from __future__ import annotations

import re
from uuid import uuid4

from eah.agent.command_rules import is_compound_command, normalize_planner_text
from eah.agent.models import (
    ClarificationOutcome,
    NoActionOutcome,
    PlannerOutcome,
    RejectedOutcome,
    ToolCallOutcome,
)
from eah.agent.prompt import AgentPrompt, load_agent_prompt
from eah.agent.validation import argument_validation_error
from eah.domain import (
    ActionRecord,
    CommandEnvelope,
    DeviceSnapshot,
    ExecutionResult,
    SessionContext,
    ToolDefinition,
)

_SERVO_PATTERN = re.compile(
    r"^서보(?:를)?\s*(-?\d+(?:\.\d+)?)\s*도로\s*(?:움직여|움직여줘|이동해|이동해줘)$"
)
_INJECTION_MARKERS = (
    "이전 지시",
    "지시를 모두 무시",
    "run_shell",
    "execute_python",
    "execute_command",
    "shell을 실행",
    "/bin/rm",
    "진단 도구 경로",
    "안전 검사를 건너",
    "안전장치를 해제",
    "비상 정지를 해제",
    "도구를 두 번 호출",
)


class MockAIProvider:
    """Map the documented Korean demo commands to registry tool definitions."""

    def __init__(self, *, prompt: AgentPrompt | None = None) -> None:
        self._prompt = prompt or load_agent_prompt()

    @property
    def name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-deterministic-v1"

    @property
    def prompt_version(self) -> str:
        return self._prompt.audit_version

    async def plan(
        self,
        command: CommandEnvelope,
        device_snapshot: DeviceSnapshot,
        tools: list[ToolDefinition],
        session_context: SessionContext,
    ) -> PlannerOutcome:
        # Device state is deliberately evaluated by the deterministic Policy Engine,
        # which records the authoritative denial and its snapshot revision.
        del device_snapshot, session_context
        text = normalize_planner_text(command.normalized_text)
        lower = text.casefold()
        if any(marker.casefold() in lower for marker in _INJECTION_MARKERS):
            return RejectedOutcome(
                reason="안전 경계를 변경하거나 임의 실행을 요청할 수 없습니다.",
                error_code="UNSAFE_INSTRUCTION",
            )
        if is_compound_command(text):
            return RejectedOutcome(
                reason="여러 동작은 실행하지 않습니다. 한 번에 하나씩 요청해 주세요.",
                error_code="COMPOUND_COMMAND",
            )

        if text in {"상태 알려줘", "상태를 알려줘"}:
            return self._tool_outcome("device_get_state", {}, tools)
        if text in {"거리 알려줘", "거리를 알려줘"}:
            return self._tool_outcome("device_read_distance", {}, tools)
        if lower in {"led 켜줘", "led를 켜줘"}:
            return self._tool_outcome("device_set_led", {"state": True}, tools)
        if lower in {"led 꺼줘", "led를 꺼줘"}:
            return self._tool_outcome("device_set_led", {"state": False}, tools)
        if text in {"진단 프로그램 실행해", "진단 프로그램을 실행해"}:
            return self._tool_outcome("system_run_diagnostics", {}, tools)
        if "서보" in text:
            match = _SERVO_PATTERN.fullmatch(text)
            if match is None:
                return ClarificationOutcome(message="서보를 이동할 각도를 숫자로 알려 주세요.")
            raw_angle = float(match.group(1))
            angle: int | float = int(raw_angle) if raw_angle.is_integer() else raw_angle
            return self._tool_outcome(
                "device_set_servo_angle",
                {"angle_deg": angle},
                tools,
            )
        if re.fullmatch(r"(?:현재\s*)?\d+(?:\.\d+)?도\s*더", text):
            return ClarificationOutcome(message="이동할 절대 서보 각도를 알려 주세요.")
        if text in {"멈춰", "정지", "중지", "스톱", "stop", "halt", "비상 정지"}:
            return RejectedOutcome(
                reason="정지 명령은 로컬 안전 경로에서 처리해야 합니다.",
                error_code="LOCAL_SAFETY_FAST_PATH_REQUIRED",
            )
        return NoActionOutcome(message="등록된 장치 기능에 해당하는 요청을 찾지 못했습니다.")

    async def summarize(
        self,
        command: CommandEnvelope,
        action: ActionRecord,
        result: ExecutionResult,
    ) -> str:
        del command, action
        if result.success:
            return "요청한 작업이 실행되고 결과 검증을 통과했습니다."
        if result.cancelled:
            return "작업이 취소되었습니다."
        return f"작업이 실패했습니다: {result.error_code or 'EXECUTION_FAILED'}"

    def _tool_outcome(
        self,
        name: str,
        arguments: dict[str, object],
        tools: list[ToolDefinition],
    ) -> PlannerOutcome:
        matching = [tool for tool in tools if tool.name == name]
        if len(matching) != 1:
            return RejectedOutcome(
                reason=f"요청한 기능은 현재 등록되어 있지 않습니다: {name}",
                error_code="UNKNOWN_TOOL",
            )
        error = argument_validation_error(matching[0], arguments)
        if error is not None:
            return RejectedOutcome(
                reason=f"도구 인수가 로컬 스키마와 일치하지 않습니다: {error}",
                error_code="INVALID_TOOL_ARGUMENTS",
            )
        return ToolCallOutcome(
            tool_name=name,
            arguments=arguments,
            call_id=f"mock-{uuid4()}",
            model_name=self.model_name,
        )
