"""Hardened adapter for named, locally configured process tasks.

There is intentionally no generic command, script, executable-path, environment, or
working-directory API.  Callers can only select a task that was present in trusted local
configuration when this adapter was constructed.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from jsonschema import Draft202012Validator, ValidationError

from eah.adapters.base import (
    AdapterError,
    AdapterErrorCode,
    BoundOperation,
    CancellationResult,
    DeviceSnapshot,
    ExecutionContext,
    ExecutionResult,
    JSONMapping,
    JSONValue,
    ProgressCallback,
    ProgressEvent,
    StopResult,
    VerificationResult,
    VerificationSpec,
    VerificationType,
    utc_now,
)

_SAFE_ENVIRONMENT_NAMES = frozenset({"LANG", "LC_ALL", "LC_CTYPE", "TZ"})


@dataclass(frozen=True, slots=True)
class ArgumentBinding:
    """Trusted mapping from one validated argument to distinct argv elements."""

    name: str
    flag: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("argument binding name cannot be empty")
        if self.flag is not None and (not self.flag.startswith("-") or "\x00" in self.flag):
            raise ValueError("argument flags must be fixed option tokens")


@dataclass(frozen=True, slots=True)
class ProcessTask:
    """A trusted named process task; never construct this from model/API input."""

    capability_id: str
    executable: Path
    fixed_args: tuple[str, ...] = ()
    working_directory: Path = Path(".")
    timeout_ms: int = 10_000
    terminate_grace_ms: int = 750
    max_stdout_bytes: int = 65_536
    max_stderr_bytes: int = 65_536
    allowed_environment: tuple[str, ...] = ("LANG", "LC_ALL")
    argument_schema: JSONMapping = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }
    )
    argument_bindings: tuple[ArgumentBinding, ...] = ()
    trusted_file_arg_indexes: tuple[int, ...] = ()
    idempotent: bool = True
    retries: int = 0

    def __post_init__(self) -> None:
        if not self.capability_id:
            raise ValueError("process task capability_id cannot be empty")
        if self.timeout_ms <= 0 or self.terminate_grace_ms <= 0:
            raise ValueError("process timeouts must be positive")
        if self.max_stdout_bytes < 0 or self.max_stderr_bytes < 0:
            raise ValueError("process output limits cannot be negative")
        if self.retries < 0:
            raise ValueError("process retries cannot be negative")
        if self.retries and not self.idempotent:
            raise ValueError("non-idempotent process tasks cannot retry")
        if len({binding.name for binding in self.argument_bindings}) != len(self.argument_bindings):
            raise ValueError("duplicate process argument binding")
        unknown_environment = set(self.allowed_environment) - _SAFE_ENVIRONMENT_NAMES
        if unknown_environment:
            names = ", ".join(sorted(unknown_environment))
            raise ValueError(f"unsafe process environment allowlist entries: {names}")
        schema = dict(self.argument_schema)
        Draft202012Validator.check_schema(schema)
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            raise ValueError("process argument schema must be a strict object schema")
        for index in self.trusted_file_arg_indexes:
            if index < 0 or index >= len(self.fixed_args):
                raise ValueError("trusted file argument index is outside fixed_args")


@dataclass(slots=True)
class _ActiveProcess:
    process: asyncio.subprocess.Process
    task: ProcessTask


@dataclass(frozen=True, slots=True)
class _CapturedOutput:
    content: bytes
    truncated: bool


class ProcessAdapter:
    """Execute pre-registered tasks through direct argv process creation."""

    adapter_type = "process"

    def __init__(
        self,
        tasks: Mapping[str, ProcessTask],
        *,
        allowed_executable_roots: Sequence[Path],
        allowed_working_roots: Sequence[Path],
        base_environment: Mapping[str, str] | None = None,
    ) -> None:
        if not allowed_executable_roots or not allowed_working_roots:
            raise ValueError("process adapter requires explicit allowlist roots")
        self._tasks = dict(tasks)
        self._executable_roots = tuple(
            _resolve_directory(root) for root in allowed_executable_roots
        )
        self._working_roots = tuple(_resolve_directory(root) for root in allowed_working_roots)
        self._base_environment = dict(
            base_environment if base_environment is not None else os.environ
        )
        self._active: dict[UUID, _ActiveProcess] = {}
        self._active_lock = asyncio.Lock()
        self._cancelled: set[UUID] = set()
        self._connected = False
        for capability_id, task in self._tasks.items():
            if capability_id != task.capability_id:
                raise ValueError("process task map key must match capability_id")
            self._validate_task_security(task)

    async def connect(self) -> None:
        """Re-check task security at connection time to narrow replacement races."""

        for task in self._tasks.values():
            self._validate_task_security(task)
        self._connected = True

    async def disconnect(self) -> None:
        """Stop all task process groups before disconnecting."""

        await self.stop_all("process adapter disconnect")
        self._connected = False

    async def snapshot(self) -> DeviceSnapshot:
        """Return process-adapter health without exposing configuration paths."""

        async with self._active_lock:
            active_count = len(self._active)
        return DeviceSnapshot(
            "local-process",
            {
                "online": self._connected,
                "controller_ready": self._connected,
                "estop_latched": False,
                "active_task_count": active_count,
            },
            1 + active_count,
        )

    async def execute(
        self,
        operation: BoundOperation,
        arguments: JSONMapping,
        context: ExecutionContext,
        progress: ProgressCallback,
    ) -> ExecutionResult:
        """Execute a named task after schema and filesystem validation."""

        if not self._connected:
            return _failed_result(AdapterErrorCode.DEVICE_OFFLINE, "process adapter is offline")
        task = self._tasks.get(operation.name)
        if task is None:
            return _failed_result(
                AdapterErrorCode.UNSUPPORTED_OPERATION, "unknown named process task"
            )
        if operation.idempotent != task.idempotent:
            return _failed_result(
                AdapterErrorCode.PROCESS_SECURITY_VIOLATION,
                "operation idempotency does not match trusted task configuration",
            )
        try:
            Draft202012Validator(dict(task.argument_schema)).validate(dict(arguments))
            argument_argv = _build_argument_argv(task, arguments)
            self._validate_task_security(task)
        except ValidationError as exc:
            return _failed_result(AdapterErrorCode.INVALID_ARGUMENTS, exc.message)
        except AdapterError as exc:
            return _failed_result(exc.code, str(exc))
        await progress(ProgressEvent(context.action_id, 1, 0.0, "named task starting"))
        attempts = task.retries + 1 if task.idempotent else 1
        last_result: ExecutionResult | None = None
        for attempt in range(attempts):
            last_result = await self._run_once(task, argument_argv, context)
            if last_result.error_code is not AdapterErrorCode.ADAPTER_TIMEOUT:
                break
            if attempt + 1 < attempts:
                await progress(
                    ProgressEvent(
                        context.action_id,
                        attempt + 2,
                        None,
                        "idempotent task retry after timeout",
                    )
                )
        assert last_result is not None
        if last_result.success:
            await progress(
                ProgressEvent(context.action_id, attempts + 2, 100.0, "named task finished")
            )
        return last_result

    async def _run_once(
        self,
        task: ProcessTask,
        argument_argv: tuple[str, ...],
        context: ExecutionContext,
    ) -> ExecutionResult:
        started_at = utc_now()
        executable = self._validated_executable(task)
        working_directory = self._validated_working_directory(task)
        fixed_args = self._validated_fixed_args(task, working_directory)
        environment = {
            name: self._base_environment[name]
            for name in task.allowed_environment
            if name in self._base_environment
        }
        try:
            process = await asyncio.create_subprocess_exec(
                str(executable),
                *fixed_args,
                *argument_argv,
                cwd=str(working_directory),
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return ExecutionResult(
                False,
                error_code=AdapterErrorCode.EXECUTION_FAILED,
                error_message=(
                    f"named task could not start: {exc.strerror or exc.__class__.__name__}"
                ),
                started_at=started_at,
                finished_at=utc_now(),
            )
        async with self._active_lock:
            self._active[context.action_id] = _ActiveProcess(process, task)
        stdout_task = asyncio.create_task(_read_limited(process.stdout, task.max_stdout_bytes))
        stderr_task = asyncio.create_task(_read_limited(process.stderr, task.max_stderr_bytes))
        timeout_s = min(task.timeout_ms, context.timeout_ms) / 1000
        timed_out = False
        try:
            async with asyncio.timeout(timeout_s):
                exit_code = await process.wait()
        except TimeoutError:
            timed_out = True
            await _terminate_process_group(process, task.terminate_grace_ms / 1000)
            exit_code = await process.wait()
        except asyncio.CancelledError:
            await _terminate_process_group(process, task.terminate_grace_ms / 1000)
            raise
        finally:
            stdout_capture, stderr_capture = await asyncio.gather(stdout_task, stderr_task)
            async with self._active_lock:
                self._active.pop(context.action_id, None)
                was_cancelled = context.action_id in self._cancelled
                self._cancelled.discard(context.action_id)
        finished_at = utc_now()
        data = _process_result_data(
            exit_code, stdout_capture, stderr_capture, timed_out, started_at, finished_at
        )
        if was_cancelled:
            return ExecutionResult(
                False,
                data,
                AdapterErrorCode.EXECUTION_CANCELLED,
                "named task was cancelled",
                started_at,
                finished_at,
            )
        if timed_out:
            return ExecutionResult(
                False,
                data,
                AdapterErrorCode.ADAPTER_TIMEOUT,
                "named task timed out",
                started_at,
                finished_at,
            )
        if exit_code != 0:
            return ExecutionResult(
                False,
                data,
                AdapterErrorCode.PROCESS_EXIT_NONZERO,
                f"named task exited with code {exit_code}",
                started_at,
                finished_at,
            )
        return ExecutionResult(True, data, started_at=started_at, finished_at=finished_at)

    async def cancel(self, action_id: UUID, reason: str) -> CancellationResult:
        """Terminate an active task's entire process group."""

        del reason
        async with self._active_lock:
            active = self._active.get(action_id)
            if active is None:
                return CancellationResult(False, action_id, "action is not active")
            self._cancelled.add(action_id)
        await _terminate_process_group(active.process, active.task.terminate_grace_ms / 1000)
        return CancellationResult(True, action_id, "process group termination requested")

    async def stop_all(self, reason: str) -> StopResult:
        """Terminate all task process groups via the high-priority control path."""

        del reason
        async with self._active_lock:
            active_items = tuple(self._active.items())
            self._cancelled.update(action_id for action_id, _ in active_items)
        await asyncio.gather(
            *(
                _terminate_process_group(active.process, active.task.terminate_grace_ms / 1000)
                for _, active in active_items
            )
        )
        return StopResult(
            True,
            False,
            tuple(action_id for action_id, _ in active_items),
            "all named process tasks stopped",
        )

    async def emergency_stop(self, reason: str) -> StopResult:
        """Terminate all process groups; the Safety Supervisor owns the global latch."""

        result = await self.stop_all(reason)
        return StopResult(True, True, result.stopped_action_ids, "process tasks emergency-stopped")

    async def verify(
        self, verification: VerificationSpec, arguments: JSONMapping
    ) -> VerificationResult:
        """Process results are verified by exit/result validation, not mutable state."""

        del arguments
        if verification.type in {VerificationType.NONE, VerificationType.ADAPTER}:
            return VerificationResult(True, message="process exit result is authoritative")
        return VerificationResult(
            False, message="process adapter has no state verification binding"
        )

    def _validate_task_security(self, task: ProcessTask) -> None:
        self._validated_executable(task)
        working_directory = self._validated_working_directory(task)
        self._validated_fixed_args(task, working_directory)

    def _validated_fixed_args(self, task: ProcessTask, working_directory: Path) -> tuple[str, ...]:
        fixed_args = list(task.fixed_args)
        for index in task.trusted_file_arg_indexes:
            candidate = Path(fixed_args[index])
            if not candidate.is_absolute():
                candidate = working_directory / candidate
            fixed_args[index] = str(
                _validated_regular_file(candidate, self._working_roots, require_executable=False)
            )
        return tuple(fixed_args)

    def _validated_executable(self, task: ProcessTask) -> Path:
        _validated_regular_file(task.executable, self._executable_roots, require_executable=True)
        # Execute through the already validated configured path so a Python virtual
        # environment retains its pyvenv.cfg semantics. The symlink target, file type,
        # permissions, and allowlist containment were checked immediately above.
        return task.executable.absolute()

    def _validated_working_directory(self, task: ProcessTask) -> Path:
        resolved = task.working_directory.resolve(strict=True)
        if not resolved.is_dir() or not _inside_any_root(resolved, self._working_roots):
            raise AdapterError(
                AdapterErrorCode.PROCESS_SECURITY_VIOLATION,
                "task working directory is outside its allowlist",
            )
        return resolved


def _resolve_directory(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"allowlist root is not a directory: {path}")
    return resolved


def _inside_any_root(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _validated_regular_file(path: Path, roots: Sequence[Path], *, require_executable: bool) -> Path:
    try:
        resolved = path.resolve(strict=True)
        file_stat = resolved.stat()
    except OSError as exc:
        raise AdapterError(
            AdapterErrorCode.PROCESS_SECURITY_VIOLATION, "trusted task file is unavailable"
        ) from exc
    if not _inside_any_root(resolved, roots):
        raise AdapterError(
            AdapterErrorCode.PROCESS_SECURITY_VIOLATION,
            "trusted task file resolves outside its allowlist",
        )
    if not stat.S_ISREG(file_stat.st_mode):
        raise AdapterError(
            AdapterErrorCode.PROCESS_SECURITY_VIOLATION, "trusted task file is not regular"
        )
    if file_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise AdapterError(
            AdapterErrorCode.PROCESS_SECURITY_VIOLATION,
            "group/world-writable trusted task file is forbidden",
        )
    if require_executable and not os.access(resolved, os.X_OK):
        raise AdapterError(
            AdapterErrorCode.PROCESS_SECURITY_VIOLATION, "trusted executable is not executable"
        )
    return resolved


def _build_argument_argv(task: ProcessTask, arguments: JSONMapping) -> tuple[str, ...]:
    bindings = {binding.name: binding for binding in task.argument_bindings}
    if set(arguments) != set(arguments) & set(bindings):
        raise AdapterError(
            AdapterErrorCode.INVALID_ARGUMENTS, "validated argument has no trusted argv binding"
        )
    argv: list[str] = []
    for binding in task.argument_bindings:
        if binding.name not in arguments:
            continue
        if binding.flag is not None:
            argv.append(binding.flag)
        argv.append(_argument_token(arguments[binding.name]))
    return tuple(argv)


def _argument_token(value: JSONValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, str | int | float):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def _read_limited(stream: asyncio.StreamReader | None, maximum_bytes: int) -> _CapturedOutput:
    if stream is None:
        return _CapturedOutput(b"", False)
    chunks: list[bytes] = []
    retained = 0
    truncated = False
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        remaining = maximum_bytes - retained
        if remaining > 0:
            kept = chunk[:remaining]
            chunks.append(kept)
            retained += len(kept)
        if len(chunk) > max(remaining, 0):
            truncated = True
    return _CapturedOutput(b"".join(chunks), truncated)


async def _terminate_process_group(
    process: asyncio.subprocess.Process, grace_seconds: float
) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        async with asyncio.timeout(grace_seconds):
            await process.wait()
            return
    except TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await process.wait()


def _process_result_data(
    exit_code: int,
    stdout: _CapturedOutput,
    stderr: _CapturedOutput,
    timed_out: bool,
    started_at: datetime,
    finished_at: datetime,
) -> JSONMapping:
    stdout_text = stdout.content.decode("utf-8", errors="replace")
    stderr_text = stderr.content.decode("utf-8", errors="replace")
    parsed_stdout: JSONValue = None
    try:
        parsed_stdout = cast(JSONValue, json.loads(stdout_text)) if stdout_text else None
    except json.JSONDecodeError:
        parsed_stdout = None
    duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
    return {
        "exit_code": exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "stdout_json": parsed_stdout,
        "timed_out": timed_out,
        "stdout_truncated": stdout.truncated,
        "stderr_truncated": stderr.truncated,
        "truncated": stdout.truncated or stderr.truncated,
        "duration_ms": duration_ms,
    }


def _failed_result(code: AdapterErrorCode, message: str) -> ExecutionResult:
    now = utc_now()
    return ExecutionResult(
        False, error_code=code, error_message=message, started_at=now, finished_at=now
    )
