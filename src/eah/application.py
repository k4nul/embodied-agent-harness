"""Trusted composition root for the gateway runtime."""

from __future__ import annotations

import asyncio
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

from eah.adapters.base import DeviceAdapter, JSONMapping
from eah.adapters.process import ProcessAdapter, ProcessTask
from eah.adapters.simulator import SimulatorAdapter, SimulatorConfig
from eah.agent import AIProvider, MockAIProvider, OpenAIProvider
from eah.audit import AuditLog
from eah.capabilities import CapabilityRegistry
from eah.config import Settings
from eah.domain import ActionRecord, ActorType, InvalidTransitionEvent
from eah.persistence import ActionRepository, CommandRepository, Database
from eah.policy import ConfirmationManager, PolicyConfig, PolicyEngine
from eah.runtime import EventBus, ExecutionSupervisor
from eah.runtime.service import CommandService, PolicyPreExecutionValidator
from eah.safety import SafetySupervisor
from eah.voice import (
    MockTranscriptionProvider,
    OpenAITranscriptionProvider,
    TranscriptionProvider,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(slots=True)
class ApplicationContext:
    """Long-lived dependencies owned by one server or CLI invocation."""

    settings: Settings
    database: Database
    registry: CapabilityRegistry
    audit: AuditLog
    actions: ActionRepository
    event_bus: EventBus
    supervisor: ExecutionSupervisor
    safety: SafetySupervisor
    command_service: CommandService
    transcription: TranscriptionProvider
    simulators: dict[str, SimulatorAdapter]
    process_adapter: ProcessAdapter
    migration_head: str

    async def readiness(self) -> dict[str, object]:
        """Probe deterministic local dependencies without requiring OpenAI availability."""

        database_ok = await self.database.healthy()
        migration_revision = await self.database.migration_revision()
        migration_current = migration_revision == self.migration_head
        test_schema = self.settings.environment == "test" and migration_revision is None
        migration_ok = migration_current or test_schema
        registry_report = self.registry.validate()
        adapter_states: dict[str, bool] = {}
        for device in self.registry.devices:
            if device.spec.adapter.type.value == "simulator":
                snapshot = await self.supervisor.snapshot(device.device_id)
                adapter_states[device.device_id] = snapshot.online
        ready = (
            database_ok and migration_ok and registry_report.valid and all(adapter_states.values())
        )
        return {
            "status": "ready" if ready else "not_ready",
            "database": database_ok,
            "registry": registry_report.valid,
            "adapters": adapter_states,
            "migrations": {
                "status": "current"
                if migration_current
                else ("test_schema" if test_schema else "mismatch"),
                "current": migration_current,
                "revision": migration_revision,
                "head": self.migration_head,
            },
        }

    async def close(self) -> None:
        """Run the bounded fail-safe shutdown sequence and close persistence."""

        await self.supervisor.shutdown(self.settings.shutdown_timeout_seconds)
        await self.database.dispose()


async def build_context(
    settings: Settings,
    *,
    provider: AIProvider | None = None,
    transcription: TranscriptionProvider | None = None,
    project_root: Path = PROJECT_ROOT,
    persist_simulator_state: bool = True,
) -> ApplicationContext:
    """Build only locally trusted adapters and registries, then connect them."""

    settings.assert_safe_public_binding()
    await asyncio.to_thread(_ensure_sqlite_parent, settings.database_url, project_root)
    database = Database(settings.database_url)
    if settings.environment == "test":
        await database.initialize()
    migration_head = await asyncio.to_thread(_migration_head, project_root)
    registry = await asyncio.to_thread(
        CapabilityRegistry.load,
        _resolve_path(settings.capability_directory, project_root),
        _resolve_path(settings.device_directory, project_root),
    )
    audit = AuditLog(database)
    actions = ActionRepository(database)
    commands = CommandRepository(database)
    event_bus = EventBus()

    simulators: dict[str, SimulatorAdapter] = {}
    primary_adapters: dict[str, DeviceAdapter] = {}
    for device in registry.devices:
        if device.spec.adapter.type.value != "simulator" or not device.spec.enabled:
            continue
        delay = device.spec.adapter.settings.get(
            "operationDelayMs", settings.simulator.default_delay_ms
        )
        delay_ms = delay if isinstance(delay, int) and not isinstance(delay, bool) else 30
        simulator = SimulatorAdapter(
            SimulatorConfig(
                device_id=device.device_id,
                step_delay_ms=delay_ms,
                environment=settings.environment,
                state_path=(
                    _simulator_state_path(settings.database_url, project_root, device.device_id)
                    if persist_simulator_state
                    else None
                ),
            )
        )
        simulators[device.device_id] = simulator
        primary_adapters[device.device_id] = simulator
    if not primary_adapters:
        await database.dispose()
        raise ValueError("at least one enabled simulator device is required")

    process_adapter = await asyncio.to_thread(
        _build_process_adapter, settings, registry, project_root
    )
    routed: dict[tuple[str, str], DeviceAdapter] = {
        (device_id, "process"): process_adapter for device_id in primary_adapters
    }

    async def action_updated(action: ActionRecord) -> None:
        await actions.save(action)
        await audit.append(
            "action.status_changed",
            actor_type=ActorType.SYSTEM,
            payload={
                "status": action.status.value,
                "error_code": action.error_code.value if action.error_code is not None else None,
            },
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

    async def invalid_transition(action: ActionRecord, event: InvalidTransitionEvent) -> None:
        await audit.append(
            event.event_type,
            actor_type=ActorType.SYSTEM,
            payload={
                "from_status": event.from_status.value,
                "to_status": event.to_status.value,
                "reason": event.reason,
            },
            request_id=action.request_id,
            action_id=action.action_id,
            device_id=action.device_id,
        )

    policy = PolicyEngine(
        registry,
        PolicyConfig(
            allow_motion_without_confirmation=settings.policy.allow_motion_without_confirmation,
            force_confirmation_capabilities=settings.policy.force_confirmation,
        ),
    )
    supervisor = ExecutionSupervisor(
        primary_adapters,
        event_bus,
        operation_adapters=routed,
        action_update_hook=action_updated,
        pre_execution_validator=PolicyPreExecutionValidator(policy, audit),
        invalid_transition_hook=invalid_transition,
    )
    await supervisor.connect()
    safety = SafetySupervisor(supervisor)
    selected_provider = provider or _build_ai_provider(settings)
    selected_transcription = transcription or _build_transcription_provider(settings)
    prompt_version = getattr(selected_provider, "prompt_version", "provider-prompt-unknown")
    if not isinstance(prompt_version, str):
        prompt_version = "provider-prompt-unknown"
    command_service = CommandService(
        registry=registry,
        policy=policy,
        confirmation=ConfirmationManager(database, ttl_seconds=settings.confirmation_ttl_seconds),
        execution=supervisor,
        safety=safety,
        provider=selected_provider,
        prompt_version=prompt_version,
        commands=commands,
        actions=actions,
        audit=audit,
    )
    return ApplicationContext(
        settings=settings,
        database=database,
        registry=registry,
        audit=audit,
        actions=actions,
        event_bus=event_bus,
        supervisor=supervisor,
        safety=safety,
        command_service=command_service,
        transcription=selected_transcription,
        simulators=simulators,
        process_adapter=process_adapter,
        migration_head=migration_head,
    )


def _build_ai_provider(settings: Settings) -> AIProvider:
    if settings.ai_provider == "mock":
        return MockAIProvider()
    if settings.openai_api_key is None:
        raise ValueError("OPENAI_API_KEY is required when EAH_AI_PROVIDER=openai")
    return OpenAIProvider(
        model=settings.openai_model,
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.openai_timeout_seconds,
        max_retries=settings.openai_max_retries,
        store=settings.openai_store,
    )


def _build_transcription_provider(settings: Settings) -> TranscriptionProvider:
    if settings.ai_provider == "mock":
        return MockTranscriptionProvider(
            settings.mock_transcript,
            max_bytes=settings.audio_max_bytes,
            max_duration_seconds=settings.audio_max_duration_seconds,
        )
    if settings.openai_api_key is None:
        raise ValueError("OPENAI_API_KEY is required for OpenAI transcription")
    return OpenAITranscriptionProvider(
        model=settings.openai_transcribe_model,
        api_key=settings.openai_api_key.get_secret_value(),
        timeout_seconds=settings.openai_timeout_seconds,
        max_retries=settings.openai_max_retries,
        max_bytes=settings.audio_max_bytes,
        max_duration_seconds=settings.audio_max_duration_seconds,
    )


def _build_process_adapter(
    settings: Settings,
    registry: CapabilityRegistry,
    project_root: Path,
) -> ProcessAdapter:
    path = _resolve_path(settings.process_tasks_path, project_root)
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not isinstance(loaded.get("tasks"), dict):
        raise ValueError("trusted process task configuration requires a tasks mapping")
    tasks: dict[str, ProcessTask] = {}
    for capability_id, raw_value in loaded["tasks"].items():
        if not isinstance(capability_id, str) or not isinstance(raw_value, dict):
            raise ValueError("invalid trusted process task entry")
        capability = registry.get(capability_id)
        executable_value = raw_value.get("executable")
        fixed_value = raw_value.get("fixedArgs", [])
        working_value = raw_value.get("workingDirectory", ".")
        if not isinstance(executable_value, str) or not isinstance(working_value, str):
            raise ValueError("process executable and working directory must be trusted strings")
        if not isinstance(fixed_value, list) or not all(
            isinstance(item, str) for item in fixed_value
        ):
            raise ValueError("process fixedArgs must be trusted strings")
        executable = _resolve_executable(executable_value, project_root)
        trusted_indexes_value = raw_value.get("trustedFileArgIndexes", [])
        if not isinstance(trusted_indexes_value, list) or not all(
            isinstance(item, int) and not isinstance(item, bool) for item in trusted_indexes_value
        ):
            raise ValueError("trustedFileArgIndexes must be a trusted integer list")
        trusted_indexes = tuple(trusted_indexes_value)
        fixed_args = tuple(
            str(_resolve_path(Path(item), project_root)) if index in trusted_indexes else item
            for index, item in enumerate(fixed_value)
        )
        if capability_id == "system.run_diagnostics":
            database_path = _sqlite_database_path(settings.database_url, project_root)
            fixed_args += ("--database-path", str(database_path))
        allowed_environment = raw_value.get("allowedEnvironment", ["LANG", "LC_ALL"])
        if not isinstance(allowed_environment, list) or not all(
            isinstance(item, str) for item in allowed_environment
        ):
            raise ValueError("allowedEnvironment must be a trusted string list")
        tasks[capability_id] = ProcessTask(
            capability_id=capability_id,
            executable=executable,
            fixed_args=fixed_args,
            working_directory=_resolve_path(Path(working_value), project_root),
            timeout_ms=_trusted_int(raw_value, "timeoutMs", 10_000),
            terminate_grace_ms=_trusted_int(raw_value, "terminateGraceMs", 500),
            max_stdout_bytes=_trusted_int(raw_value, "maxStdoutBytes", 65_536),
            max_stderr_bytes=_trusted_int(raw_value, "maxStderrBytes", 65_536),
            allowed_environment=tuple(allowed_environment),
            argument_schema=cast(JSONMapping, capability.spec.tool.parameters),
            trusted_file_arg_indexes=trusted_indexes,
            idempotent=capability.spec.execution.idempotent,
            retries=capability.spec.execution.retries,
        )
    executable_roots = sorted(
        {task.executable.resolve(strict=True).parent for task in tasks.values()}
    )
    return ProcessAdapter(
        tasks,
        allowed_executable_roots=executable_roots,
        allowed_working_roots=[project_root.resolve(strict=True)],
    )


def _trusted_int(mapping: dict[str, Any], key: str, default: int) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"trusted process setting {key} must be an integer")
    return value


def _resolve_path(path: Path, project_root: Path) -> Path:
    return path if path.is_absolute() else project_root / path


def _resolve_executable(value: str, project_root: Path) -> Path:
    if value == "python3":
        return Path(sys.executable)
    if value != "uv":
        return _resolve_path(Path(value), project_root)
    candidates = [shutil.which(value), str(Path.home() / ".local/bin/uv"), "/bin/uv"]
    for candidate in candidates:
        if candidate is not None and Path(candidate).is_file():
            return Path(candidate)
    raise ValueError(f"trusted {value} executable is unavailable")


def _migration_head(project_root: Path) -> str:
    configuration = AlembicConfig(str(project_root / "alembic.ini"))
    head = ScriptDirectory.from_config(configuration).get_current_head()
    if head is None:
        raise ValueError("repository has no single Alembic head revision")
    return head


def _ensure_sqlite_parent(database_url: str, project_root: Path) -> None:
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        return
    value = database_url.removeprefix(prefix)
    path = Path(value)
    if not path.is_absolute():
        path = project_root / path
    path.parent.mkdir(parents=True, exist_ok=True)


def _sqlite_database_path(database_url: str, project_root: Path) -> Path:
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError("the diagnostics task currently requires SQLite")
    value = database_url.removeprefix(prefix)
    if value == ":memory:":
        raise ValueError("the diagnostics task requires a file-backed SQLite database")
    path = Path(value)
    return path if path.is_absolute() else (project_root / path).resolve()


def _simulator_state_path(database_url: str, project_root: Path, device_id: str) -> Path:
    database_path = _sqlite_database_path(database_url, project_root)
    return database_path.with_name(f"{database_path.name}.{device_id}.simulator.json")
