"""Typer command-line interface for local operation and development."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import mimetypes
import os
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

import typer
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from eah.adapters.simulator import SimulatorAdapter
from eah.api import create_app
from eah.application import PROJECT_ROOT, ApplicationContext, build_context
from eah.capabilities import CapabilityRegistry, RegistryValidationError
from eah.config import Settings, load_settings
from eah.domain import ActionStatus, ActorType, CommandSource
from eah.logging import configure_logging
from eah.runtime.service import CommandResponse, CommandServiceError
from eah.voice import AudioInput

app = typer.Typer(help="Policy-enforced embodied agent harness")
command_app = typer.Typer(help="Submit text or voice commands")
actions_app = typer.Typer(help="Inspect, confirm, or cancel actions")
devices_app = typer.Typer(help="Inspect configured devices")
capabilities_app = typer.Typer(help="Inspect the trusted capability registry")
safety_app = typer.Typer(help="Use local stop and E-Stop paths")
audit_app = typer.Typer(help="Verify and export the audit chain")
simulator_app = typer.Typer(help="Development-only simulator controls")

app.add_typer(command_app, name="command")
app.add_typer(actions_app, name="actions")
app.add_typer(devices_app, name="devices")
app.add_typer(capabilities_app, name="capabilities")
app.add_typer(safety_app, name="safety")
app.add_typer(audit_app, name="audit")
app.add_typer(simulator_app, name="simulator")


def _run[T](awaitable: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(awaitable)


def _settings(overrides: dict[str, object] | None = None) -> Settings:
    configured = os.environ.get("EAH_CONFIG")
    path = Path(configured) if configured else Path("config/default.yaml")
    return load_settings(path if path.exists() else None, overrides)


def _upgrade_database(settings: Settings) -> None:
    """Apply repository-controlled Alembic migrations before serving requests."""

    migration_config = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    migration_config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    alembic_command.upgrade(migration_config, "head")


async def _with_context[T](
    callback: Callable[[ApplicationContext], Awaitable[T]],
    *,
    settings: Settings | None = None,
) -> T:
    context = await build_context(settings or _settings())
    try:
        return await callback(context)
    finally:
        await context.close()


def _print_response(response: CommandResponse) -> None:
    typer.echo(json.dumps(response.model_dump(mode="json"), ensure_ascii=False, indent=2))


@app.command()
def serve(
    host: Annotated[str | None, typer.Option(help="Bind host override")] = None,
    port: Annotated[int | None, typer.Option(min=1, max=65_535)] = None,
) -> None:
    """Run the FastAPI gateway."""

    settings = _settings({"host": host, "port": port})
    settings.assert_safe_public_binding()
    configure_logging(settings.log_level, settings.json_logging)
    _upgrade_database(settings)
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


@app.command()
def doctor() -> None:
    """Check configuration, local dependencies, and trusted task security."""

    async def check() -> int:
        checks: dict[str, tuple[bool, str]] = {}
        settings = _settings()
        checks["config"] = (True, f"{settings.environment}, provider={settings.ai_provider}")
        try:
            context = await build_context(settings)
        except (OSError, ValueError, RegistryValidationError) as error:
            typer.echo(f"FAIL bootstrap: {error}")
            return 1
        try:
            ready = await context.readiness()
            checks["database"] = (bool(ready["database"]), "connection and schema")
            migration = cast_dict(ready["migrations"])
            migration_status = str(migration.get("status", "unknown"))
            checks["migrations"] = (
                migration_status in {"current", "test_schema"},
                (
                    f"{migration_status}; revision={migration.get('revision')}; "
                    f"head={migration.get('head')}"
                ),
            )
            report = context.registry.validate()
            checks["capability registry"] = (
                report.valid,
                f"{report.capability_count} capabilities, {report.device_count} devices",
            )
            data_path = Path("data")
            writable, resolved = await asyncio.to_thread(_writable_directory, data_path)
            checks["data directory"] = (writable, resolved)
            checks["AI provider"] = (
                settings.ai_provider == "mock" or settings.openai_api_key is not None,
                "mock (no key required)"
                if settings.ai_provider == "mock"
                else "OpenAI key configured",
            )
            checks["simulator"] = (
                all(bool(item) for item in cast_dict(ready["adapters"]).values()),
                ", ".join(cast_dict(ready["adapters"])),
            )
            checks["serial dependency"] = (
                importlib.util.find_spec("serial") is not None,
                "optional",
            )
            checks["ROS 2 dependency"] = (
                importlib.util.find_spec("rclpy") is not None,
                "optional; fake transport remains available",
            )
            checks["process task security"] = (True, "allowlist validation passed")
        finally:
            await context.close()
        required = {
            "config",
            "database",
            "migrations",
            "capability registry",
            "data directory",
            "AI provider",
            "simulator",
            "process task security",
        }
        for name, (ok, detail) in checks.items():
            marker = "OK" if ok else ("INFO" if name not in required else "FAIL")
            typer.echo(f"{marker:4} {name}: {detail}")
        return 0 if all(checks[name][0] for name in required) else 1

    if _run(check()) != 0:
        raise typer.Exit(1)


@command_app.command("text")
def command_text(
    text: str,
    device: Annotated[str, typer.Option()] = "sim-01",
    session_id: Annotated[UUID | None, typer.Option()] = None,
    idempotency_key: Annotated[str | None, typer.Option()] = None,
) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.text_command(
            device_id=device,
            text=text,
            session_id=session_id,
            idempotency_key=idempotency_key or str(uuid4()),
        )

    _print_response(_run(_with_context(run)))


@command_app.command("voice")
def command_voice(
    audio_path: Path,
    device: Annotated[str, typer.Option()] = "sim-01",
    locale: Annotated[str, typer.Option()] = "ko-KR",
) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        if not await asyncio.to_thread(audio_path.is_file):
            raise CommandServiceError("AUDIO_NOT_FOUND", f"파일이 없습니다: {audio_path}")
        content = await asyncio.to_thread(audio_path.read_bytes)
        mime_type = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"
        if mime_type == "audio/x-wav":
            mime_type = "audio/wav"
        transcript = await context.transcription.transcribe(
            AudioInput(content=content, mime_type=mime_type), locale
        )
        return await context.command_service.text_command(
            device_id=device,
            text=transcript.text,
            locale=locale,
            source=CommandSource.VOICE,
            transcript=transcript.text,
            idempotency_key=str(uuid4()),
        )

    _print_response(_run(_with_context(run)))


@actions_app.command("get")
def action_get(action_id: UUID) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.action_response(action_id)

    _print_response(_run(_with_context(run)))


@actions_app.command("confirm")
def action_confirm(
    action_id: UUID,
    token: Annotated[str, typer.Option(prompt=True, hide_input=True)],
) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.confirm_action(action_id, token)

    _print_response(_run(_with_context(run)))


@actions_app.command("cancel")
def action_cancel(action_id: UUID) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.cancel_action(action_id)

    _print_response(_run(_with_context(run)))


@devices_app.command("list")
def devices_list() -> None:
    registry = CapabilityRegistry.load(
        _settings().capability_directory, _settings().device_directory
    )
    for device in registry.devices:
        typer.echo(
            f"{device.device_id}\t{device.spec.adapter.type.value}\t{device.metadata.display_name}"
        )


@devices_app.command("state")
def device_state(device_id: str) -> None:
    async def run(context: ApplicationContext) -> dict[str, Any]:
        return (await context.supervisor.snapshot(device_id)).model_dump(mode="json")

    typer.echo(json.dumps(_run(_with_context(run)), ensure_ascii=False, indent=2))


@capabilities_app.command("list")
def capabilities_list() -> None:
    settings = _settings()
    registry = CapabilityRegistry.load(settings.capability_directory, settings.device_directory)
    for capability in registry.capabilities:
        typer.echo(
            f"{capability.capability_id}\t{capability.spec.risk_level.value}\t"
            f"{capability.tool_name}"
        )


@capabilities_app.command("show")
def capabilities_show(capability_id: str) -> None:
    settings = _settings()
    registry = CapabilityRegistry.load(settings.capability_directory, settings.device_directory)
    try:
        capability = registry.get(capability_id)
    except KeyError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    typer.echo(
        json.dumps(capability.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2)
    )


@capabilities_app.command("validate")
def capabilities_validate() -> None:
    settings = _settings()
    try:
        registry = CapabilityRegistry.load(settings.capability_directory, settings.device_directory)
        report = registry.validate_or_raise()
    except RegistryValidationError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    typer.echo(f"valid: {report.capability_count} capabilities, {report.device_count} devices")


@safety_app.command("stop")
def safety_stop(device_id: str) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.direct_safety_command(
            device_id=device_id, emergency=False
        )

    _print_response(_run(_with_context(run)))


@safety_app.command("emergency-stop")
def safety_emergency_stop(device_id: str) -> None:
    async def run(context: ApplicationContext) -> CommandResponse:
        return await context.command_service.direct_safety_command(
            device_id=device_id, emergency=True
        )

    _print_response(_run(_with_context(run)))


@safety_app.command("reset-estop")
def safety_reset_estop(
    device_id: str,
    simulator_only: Annotated[
        bool, typer.Option("--simulator-only", help="Required development-only acknowledgement")
    ] = False,
) -> None:
    if not simulator_only:
        typer.echo("--simulator-only is required; there is no API/GPT reset path", err=True)
        raise typer.Exit(2)

    async def run(context: ApplicationContext) -> None:
        simulator = context.simulators.get(device_id)
        if simulator is None:
            raise CommandServiceError("NOT_A_SIMULATOR", "시뮬레이터 장치가 아닙니다.")
        await simulator.reset_estop(simulator_only=True)
        await context.audit.append(
            "safety.estop_reset",
            actor_type=ActorType.SAFETY,
            payload={"simulator_only": True},
            device_id=device_id,
        )

    _run(_with_context(run))
    typer.echo(f"reset simulator E-Stop: {device_id}")


@simulator_app.command("state")
def simulator_state(device_id: str) -> None:
    device_state(device_id)


@simulator_app.command("set-distance")
def simulator_set_distance(device_id: str, distance_m: float) -> None:
    async def run(context: ApplicationContext) -> None:
        simulator = _simulator(context, device_id)
        await simulator.set_distance(distance_m)

    _run(_with_context(run))
    typer.echo(f"{device_id} distance={distance_m}")


@simulator_app.command("set-obstacle")
def simulator_set_obstacle(device_id: str, blocked: bool) -> None:
    async def run(context: ApplicationContext) -> None:
        simulator = _simulator(context, device_id)
        await simulator.set_obstacle(blocked)

    _run(_with_context(run))
    typer.echo(f"{device_id} obstacle={blocked}")


@simulator_app.command("inject-failure")
def simulator_inject_failure(device_id: str, failure: str) -> None:
    async def run(context: ApplicationContext) -> None:
        simulator = _simulator(context, device_id)
        await simulator.inject_failure(failure)

    _run(_with_context(run))
    typer.echo(f"{device_id} injected={failure}")


@audit_app.command("verify")
def audit_verify() -> None:
    async def run(context: ApplicationContext) -> tuple[bool, str]:
        result = await context.audit.verify()
        return result.valid, json.dumps(result.model_dump(mode="json"), ensure_ascii=False)

    valid, rendered = _run(_with_context(run))
    typer.echo(rendered)
    if not valid:
        raise typer.Exit(1)


@audit_app.command("export")
def audit_export(
    format_name: Annotated[str, typer.Option("--format")] = "jsonl",
    output: Annotated[Path | None, typer.Option()] = None,
) -> None:
    if format_name != "jsonl":
        typer.echo("only jsonl is supported", err=True)
        raise typer.Exit(2)

    async def run(context: ApplicationContext) -> str:
        return await context.audit.export_jsonl()

    content = _run(_with_context(run))
    if output is None:
        typer.echo(content, nl=False)
    else:
        output.write_text(content, encoding="utf-8")


@audit_app.command("show")
def audit_show(action_id: Annotated[UUID, typer.Option("--action-id")]) -> None:
    async def run(context: ApplicationContext) -> str:
        return await context.audit.export_jsonl(action_id=action_id)

    typer.echo(_run(_with_context(run)), nl=False)


@app.command()
def demo() -> None:
    """Run the complete mock-AI/simulator/process/safety scenario."""

    try:
        _run(_demo())
    except (AssertionError, CommandServiceError, RuntimeError, ValueError) as error:
        typer.echo(f"DEMO FAILED: {error}", err=True)
        raise typer.Exit(1) from error


async def _demo() -> None:
    settings = _settings({"ai_provider": "mock", "environment": "development"})
    await asyncio.to_thread(_upgrade_database, settings)
    context = await build_context(settings, persist_simulator_state=False)
    service = context.command_service

    async def submit(text: str) -> CommandResponse:
        return await service.text_command(
            device_id="sim-01", text=text, idempotency_key=str(uuid4())
        )

    try:
        state = await submit("상태 알려줘")
        assert state.status == ActionStatus.SUCCEEDED
        typer.echo("1. 상태 조회: SUCCEEDED")

        led = await submit("LED 켜줘")
        assert led.status == ActionStatus.SUCCEEDED
        assert (await context.supervisor.snapshot("sim-01")).led.on
        typer.echo("2. LED: ON, verification passed")

        distance = await submit("거리 알려줘")
        assert distance.status == ActionStatus.SUCCEEDED
        typer.echo("3. 거리 조회: SUCCEEDED")

        before = (await context.supervisor.snapshot("sim-01")).servo.angle_deg
        servo = await submit("서보를 45도로 움직여")
        assert servo.status == ActionStatus.AWAITING_CONFIRMATION
        assert servo.confirmation is not None and servo.action_id is not None
        assert (await context.supervisor.snapshot("sim-01")).servo.angle_deg == before
        typer.echo("4-5. Servo: confirmation required; pre-confirm state unchanged")
        async with context.event_bus.subscribe() as events:
            confirmed_task = asyncio.create_task(
                service.confirm_action(servo.action_id, servo.confirmation.token)
            )
            progress_count = 0
            while not confirmed_task.done():
                try:
                    event = await asyncio.wait_for(events.get(), timeout=0.1)
                except TimeoutError:
                    continue
                if event.event_type == "action.progress":
                    progress_count += 1
                    typer.echo(f"   progress: {event.payload.get('percent')}%")
            confirmed = await confirmed_task
        assert confirmed.status == ActionStatus.SUCCEEDED
        assert progress_count > 0
        assert (await context.supervisor.snapshot("sim-01")).servo.angle_deg == 45
        typer.echo("6-8. Servo: confirmed, executed, verification passed")

        diagnostics = await submit("진단 프로그램 실행해")
        assert diagnostics.status == ActionStatus.SUCCEEDED
        typer.echo("9. Diagnostics: allowlisted process SUCCEEDED")

        long_motion = await submit("서보를 120도로 움직여")
        assert long_motion.confirmation is not None and long_motion.action_id is not None
        running = asyncio.create_task(
            service.confirm_action(long_motion.action_id, long_motion.confirmation.token)
        )
        for _ in range(100):
            if await context.supervisor.active_action_ids("sim-01"):
                break
            await asyncio.sleep(0.005)
        stopped = await submit("멈춰")
        motion_result = await running
        assert stopped.status == ActionStatus.SUCCEEDED
        assert motion_result.status in {ActionStatus.ABORTED, ActionStatus.CANCELLED}
        typer.echo("10-11. Stop fast path: active servo aborted without GPT")

        estop = await submit("비상 정지")
        assert estop.status == ActionStatus.SUCCEEDED
        assert (await context.supervisor.snapshot("sim-01")).estop_latched
        rejected = await submit("서보를 30도로 움직여")
        assert rejected.status == ActionStatus.REJECTED
        typer.echo("12-13. Emergency stop latched; subsequent motion rejected")

        verification = await context.audit.verify()
        assert verification.valid
        typer.echo(f"14. Audit chain: valid ({verification.event_count} events)")
        typer.echo("DEMO PASSED")
    finally:
        await context.close()


def _simulator(context: ApplicationContext, device_id: str) -> SimulatorAdapter:
    simulator = context.simulators.get(device_id)
    if simulator is None:
        raise CommandServiceError("NOT_A_SIMULATOR", f"unknown simulator: {device_id}")
    return simulator


def cast_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _writable_directory(path: Path) -> tuple[bool, str]:
    return os.access(path, os.W_OK), str(path.resolve())


if __name__ == "__main__":
    app()
