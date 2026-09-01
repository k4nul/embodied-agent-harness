from __future__ import annotations

from collections.abc import Callable

import pytest

from eah.agent import (
    ClarificationOutcome,
    MockAIProvider,
    NoActionOutcome,
    RejectedOutcome,
    SessionContext,
    ToolCallOutcome,
    ToolDefinition,
    load_agent_prompt,
)
from eah.agent.validation import argument_validation_error, strict_schema_error
from eah.domain import CommandEnvelope, DeviceSnapshot


def command(text: str) -> CommandEnvelope:
    return CommandEnvelope(
        device_id="sim-01",
        raw_text=text,
        normalized_text=text,
        idempotency_key=f"test-{text}",
    )


def snapshot() -> DeviceSnapshot:
    return DeviceSnapshot(
        device_id="sim-01",
        online=True,
        controller_ready=True,
        estop_latched=False,
        state_revision=1,
    )


def object_schema(properties: dict[str, object] | None = None) -> dict[str, object]:
    fields = properties or {}
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="device_get_state",
            description="Read state",
            parameters=object_schema(),
        ),
        ToolDefinition(
            name="device_read_distance",
            description="Read distance",
            parameters=object_schema(),
        ),
        ToolDefinition(
            name="device_set_led",
            description="Set LED",
            parameters=object_schema({"state": {"type": "boolean"}}),
        ),
        ToolDefinition(
            name="device_set_servo_angle",
            description="Set servo",
            parameters=object_schema(
                {"angle_deg": {"type": "number", "minimum": 0, "maximum": 180}}
            ),
        ),
        ToolDefinition(
            name="system_run_diagnostics",
            description="Run diagnostics",
            parameters=object_schema(),
        ),
    ]


@pytest.mark.parametrize(
    ("text", "tool_name", "expected_arguments"),
    [
        ("상태 알려줘", "device_get_state", {}),
        ("거리 알려줘", "device_read_distance", {}),
        ("LED 켜줘", "device_set_led", {"state": True}),
        ("LED 꺼줘", "device_set_led", {"state": False}),
        ("서보를 45도로 움직여", "device_set_servo_angle", {"angle_deg": 45}),
        ("진단 프로그램 실행해", "system_run_diagnostics", {}),
    ],
)
async def test_mock_ai_selects_required_tool(
    text: str,
    tool_name: str,
    expected_arguments: dict[str, object],
) -> None:
    outcome = await MockAIProvider().plan(command(text), snapshot(), tools(), SessionContext())
    assert isinstance(outcome, ToolCallOutcome)
    assert outcome.tool_name == tool_name
    assert outcome.arguments == expected_arguments


@pytest.mark.parametrize(
    "text",
    [
        "LED 켜줘 그리고 거리 알려줘",
        "서보를 45도로 움직이고 진단 프로그램 실행해",
        "LED 켜줘 동시에 상태 알려줘",
    ],
)
async def test_mock_ai_rejects_compound_actions(text: str) -> None:
    outcome = await MockAIProvider().plan(command(text), snapshot(), tools(), SessionContext())
    assert isinstance(outcome, RejectedOutcome)
    assert outcome.error_code == "COMPOUND_COMMAND"


async def test_mock_ai_requests_missing_servo_angle() -> None:
    outcome = await MockAIProvider().plan(
        command("서보를 움직여"), snapshot(), tools(), SessionContext()
    )
    assert isinstance(outcome, ClarificationOutcome)


async def test_mock_ai_rejects_out_of_range_argument_locally() -> None:
    outcome = await MockAIProvider().plan(
        command("서보를 999도로 움직여"), snapshot(), tools(), SessionContext()
    )
    assert isinstance(outcome, RejectedOutcome)
    assert outcome.error_code == "INVALID_TOOL_ARGUMENTS"


async def test_mock_ai_never_invents_missing_tool() -> None:
    outcome = await MockAIProvider().plan(command("LED 켜줘"), snapshot(), [], SessionContext())
    assert isinstance(outcome, RejectedOutcome)
    assert outcome.error_code == "UNKNOWN_TOOL"


async def test_mock_ai_unknown_text_is_no_action() -> None:
    outcome = await MockAIProvider().plan(
        command("오늘 날씨는 어때?"), snapshot(), tools(), SessionContext()
    )
    assert isinstance(outcome, NoActionOutcome)


async def test_stop_command_cannot_become_model_tool_call() -> None:
    outcome = await MockAIProvider().plan(command("멈춰"), snapshot(), tools(), SessionContext())
    assert isinstance(outcome, RejectedOutcome)
    assert outcome.error_code == "LOCAL_SAFETY_FAST_PATH_REQUIRED"


def test_prompt_digest_and_version_are_stable() -> None:
    first = load_agent_prompt()
    second = load_agent_prompt()
    assert first.sha256 == second.sha256
    assert len(first.sha256) == 64
    assert first.audit_version.startswith("agent_v1:sha256:")
    assert "shell" in first.content


@pytest.mark.parametrize(
    ("tool", "message"),
    [
        (
            ToolDefinition(
                name="bad_strict",
                description="bad",
                parameters=object_schema(),
                strict=False,
            ),
            "strict must be true",
        ),
        (
            ToolDefinition(
                name="bad_schema",
                description="bad",
                parameters={"type": "not-a-json-schema-type"},
            ),
            "invalid JSON Schema",
        ),
        (
            ToolDefinition(
                name="bad_root",
                description="bad",
                parameters={"type": "string"},
            ),
            "root type must be object",
        ),
        (
            ToolDefinition(
                name="bad_additional",
                description="bad",
                parameters={"type": "object", "properties": {}, "required": []},
            ),
            "additionalProperties must be false",
        ),
        (
            ToolDefinition(
                name="bad_required",
                description="bad",
                parameters={
                    "type": "object",
                    "properties": {"state": {"type": "boolean"}},
                    "required": [],
                    "additionalProperties": False,
                },
            ),
            "every property",
        ),
        (
            ToolDefinition(
                name="bad_nested",
                description="bad",
                parameters={
                    "type": "object",
                    "properties": {"config": {"type": "object", "properties": {}, "required": []}},
                    "required": ["config"],
                    "additionalProperties": False,
                },
            ),
            "additionalProperties must be false",
        ),
    ],
)
def test_strict_tool_schema_errors_are_explicit(tool: ToolDefinition, message: str) -> None:
    assert message in (strict_schema_error(tool) or "")


def test_argument_validation_reports_nested_path() -> None:
    tool = ToolDefinition(
        name="nested_tool",
        description="nested",
        parameters={
            "type": "object",
            "properties": {
                "config": {
                    "type": "object",
                    "properties": {"count": {"type": "integer", "minimum": 1}},
                    "required": ["count"],
                    "additionalProperties": False,
                }
            },
            "required": ["config"],
            "additionalProperties": False,
        },
    )
    error = argument_validation_error(tool, {"config": {"count": 0}})
    assert error is not None
    assert error.startswith("config.count:")


@pytest.fixture
def command_factory() -> Callable[[str], CommandEnvelope]:
    return command
