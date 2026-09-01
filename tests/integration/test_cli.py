from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from eah.cli.app import app


@pytest.fixture
def cli_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv(
        "EAH_DATABASE_URL",
        f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}",
    )
    monkeypatch.setenv("EAH_AI_PROVIDER", "mock")
    monkeypatch.setenv("EAH_ENVIRONMENT", "test")
    return CliRunner()


def _json_output(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert isinstance(parsed, dict)
    return parsed


def test_registry_device_and_doctor_commands(cli_runner: CliRunner) -> None:
    capabilities = cli_runner.invoke(app, ["capabilities", "list"])
    assert capabilities.exit_code == 0
    assert "device.set_servo_angle\tMOTION\tdevice_set_servo_angle" in capabilities.output

    shown = cli_runner.invoke(app, ["capabilities", "show", "device.set_led"])
    assert _json_output(shown)["metadata"]["id"] == "device.set_led"

    validated = cli_runner.invoke(app, ["capabilities", "validate"])
    assert validated.exit_code == 0
    assert "valid: 6 capabilities, 3 devices" in validated.output

    devices = cli_runner.invoke(app, ["devices", "list"])
    assert devices.exit_code == 0
    assert "sim-01\tsimulator" in devices.output

    state = _json_output(cli_runner.invoke(app, ["devices", "state", "sim-01"]))
    assert state["online"] is True
    assert state["servo"]["angle_deg"] == 90

    simulator_state = _json_output(cli_runner.invoke(app, ["simulator", "state", "sim-01"]))
    assert simulator_state["estop_latched"] is False

    doctor = cli_runner.invoke(app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "OK   database" in doctor.output
    assert "process task security" in doctor.output


def test_text_voice_action_confirmation_and_cancellation(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    led = _json_output(
        cli_runner.invoke(
            app,
            ["command", "text", "LED 켜줘", "--idempotency-key", "cli-led"],
        )
    )
    assert led["status"] == "SUCCEEDED"

    motion = _json_output(
        cli_runner.invoke(
            app,
            [
                "command",
                "text",
                "서보를 45도로 움직여",
                "--idempotency-key",
                "cli-servo",
            ],
        )
    )
    assert motion["status"] == "AWAITING_CONFIRMATION"
    action_id = motion["action_id"]
    token = motion["confirmation"]["token"]

    pending = _json_output(cli_runner.invoke(app, ["actions", "get", action_id]))
    assert pending["status"] == "AWAITING_CONFIRMATION"

    confirmed = _json_output(
        cli_runner.invoke(app, ["actions", "confirm", action_id, "--token", token])
    )
    assert confirmed["status"] == "SUCCEEDED"

    second_motion = _json_output(
        cli_runner.invoke(
            app,
            [
                "command",
                "text",
                "서보를 120도로 움직여",
                "--idempotency-key",
                "cli-cancel",
            ],
        )
    )
    cancelled = _json_output(
        cli_runner.invoke(app, ["actions", "cancel", second_motion["action_id"]])
    )
    assert cancelled["status"] == "CANCELLED"

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"RIFF-mock-audio")
    voice = _json_output(cli_runner.invoke(app, ["command", "voice", str(audio)]))
    assert voice["status"] == "SUCCEEDED"
    assert voice["transcript"] == "상태 알려줘"


def test_safety_and_simulator_development_commands(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = _json_output(cli_runner.invoke(app, ["safety", "stop", "sim-01"]))
    assert stopped["status"] == "SUCCEEDED"

    emergency = _json_output(cli_runner.invoke(app, ["safety", "emergency-stop", "sim-01"]))
    assert emergency["status"] == "SUCCEEDED"
    latched = _json_output(cli_runner.invoke(app, ["devices", "state", "sim-01"]))
    assert latched["estop_latched"] is True

    reset_denied = cli_runner.invoke(app, ["safety", "reset-estop", "sim-01"])
    assert reset_denied.exit_code == 2
    assert "--simulator-only is required" in reset_denied.output

    monkeypatch.setenv("EAH_ENVIRONMENT", "development")
    reset = cli_runner.invoke(
        app,
        ["safety", "reset-estop", "sim-01", "--simulator-only"],
    )
    assert reset.exit_code == 0
    assert "reset simulator E-Stop" in reset.output
    released = _json_output(cli_runner.invoke(app, ["devices", "state", "sim-01"]))
    assert released["estop_latched"] is False

    distance = cli_runner.invoke(
        app,
        ["simulator", "set-distance", "sim-01", "0.15"],
    )
    assert distance.exit_code == 0
    assert "distance=0.15" in distance.output
    distance_state = _json_output(cli_runner.invoke(app, ["devices", "state", "sim-01"]))
    assert distance_state["distance_sensor"]["distance_m"] == 0.15

    obstacle = cli_runner.invoke(
        app,
        ["simulator", "set-obstacle", "sim-01", "true"],
    )
    assert obstacle.exit_code == 0
    assert "obstacle=True" in obstacle.output
    obstacle_state = _json_output(cli_runner.invoke(app, ["devices", "state", "sim-01"]))
    assert obstacle_state["obstacle_clear"] is False

    injected = cli_runner.invoke(
        app,
        ["simulator", "inject-failure", "sim-01", "verification"],
    )
    assert injected.exit_code == 0
    assert "injected=verification" in injected.output
    failed_verification = _json_output(
        cli_runner.invoke(
            app,
            ["command", "text", "LED 켜줘", "--idempotency-key", "cli-fault"],
        )
    )
    assert failed_verification["status"] == "FAILED"


def test_audit_commands_and_fail_closed_cli_errors(
    cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = _json_output(
        cli_runner.invoke(
            app,
            ["command", "text", "상태 알려줘", "--idempotency-key", "cli-audit"],
        )
    )

    verified = _json_output(cli_runner.invoke(app, ["audit", "verify"]))
    assert verified["valid"] is True
    assert verified["event_count"] > 0

    exported = cli_runner.invoke(app, ["audit", "export"])
    assert exported.exit_code == 0
    first_event = json.loads(exported.output.splitlines()[0])
    assert first_event["sequence"] == 1

    output = tmp_path / "audit.jsonl"
    written = cli_runner.invoke(
        app,
        ["audit", "export", "--format", "jsonl", "--output", str(output)],
    )
    assert written.exit_code == 0
    assert output.read_text(encoding="utf-8").endswith("\n")

    shown = cli_runner.invoke(
        app,
        ["audit", "show", "--action-id", action["action_id"]],
    )
    assert shown.exit_code == 0
    assert action["action_id"] in shown.output

    unsupported = cli_runner.invoke(app, ["audit", "export", "--format", "csv"])
    assert unsupported.exit_code == 2
    assert "only jsonl is supported" in unsupported.output

    missing_capability = cli_runner.invoke(app, ["capabilities", "show", "missing.tool"])
    assert missing_capability.exit_code == 1

    missing_audio = cli_runner.invoke(app, ["command", "voice", str(tmp_path / "missing.wav")])
    assert missing_audio.exit_code == 1
    assert missing_audio.exception is not None

    captured: dict[str, object] = {}

    def fake_run(application: object, **kwargs: object) -> None:
        captured["application"] = application
        captured.update(kwargs)

    def fake_upgrade(settings: object) -> None:
        captured["migration_settings"] = settings

    monkeypatch.setattr("uvicorn.run", fake_run)
    monkeypatch.setattr(importlib.import_module("eah.cli.app"), "_upgrade_database", fake_upgrade)
    served = cli_runner.invoke(app, ["serve", "--host", "127.0.0.1", "--port", "8123"])
    assert served.exit_code == 0, served.output
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8123
    assert captured["migration_settings"] is not None


def test_complete_cli_demo(cli_runner: CliRunner) -> None:
    result = cli_runner.invoke(app, ["demo"])
    assert result.exit_code == 0, result.output
    assert "Diagnostics: allowlisted process SUCCEEDED" in result.output
    assert "Emergency stop latched" in result.output
    assert "Audit chain: valid" in result.output
    assert result.output.rstrip().endswith("DEMO PASSED")
