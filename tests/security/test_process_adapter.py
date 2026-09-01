from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from eah.adapters.base import (
    AdapterError,
    AdapterErrorCode,
    BoundOperation,
    ExecutionContext,
    VerificationSpec,
    VerificationType,
)
from eah.adapters.process import ArgumentBinding, ProcessAdapter, ProcessTask

_SYSTEM_PYTHON = Path("/usr/bin/python3")
_SYSTEM_PYTHON_ROOT = _SYSTEM_PYTHON.resolve().parent


async def _ignore_progress(_event: object) -> None:
    return None


def _script(tmp_path: Path, body: str, name: str = "task.py") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o700)
    return path


def _task(tmp_path: Path, script: Path, **overrides: object) -> ProcessTask:
    values: dict[str, object] = {
        "capability_id": "system.test",
        "executable": _SYSTEM_PYTHON,
        "fixed_args": (str(script),),
        "working_directory": tmp_path,
        "trusted_file_arg_indexes": (0,),
        "allowed_environment": (),
        "argument_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "idempotent": True,
    }
    values.update(overrides)
    return ProcessTask(**values)  # type: ignore[arg-type]


def _adapter(tmp_path: Path, task: ProcessTask) -> ProcessAdapter:
    return ProcessAdapter(
        {task.capability_id: task},
        allowed_executable_roots=(_SYSTEM_PYTHON_ROOT,),
        allowed_working_roots=(tmp_path,),
        base_environment={},
    )


@pytest.mark.asyncio
async def test_process_adapter_runs_allowlisted_json_task(tmp_path: Path) -> None:
    script = _script(tmp_path, 'import json\nprint(json.dumps({"healthy": True}))\n')
    task = _task(tmp_path, script)
    adapter = _adapter(tmp_path, task)
    await adapter.connect()
    result = await adapter.execute(
        BoundOperation(task.capability_id, "process", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert result.success
    assert result.data["stdout_json"] == {"healthy": True}
    assert result.data["exit_code"] == 0


@pytest.mark.asyncio
async def test_process_arguments_are_distinct_argv_not_shell(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "import json, sys\nprint(json.dumps({'argument': sys.argv[1]}))\n",
    )
    marker = tmp_path / "must-not-exist"
    attack = f"$(touch {marker}) ; echo unsafe"
    task = _task(
        tmp_path,
        script,
        argument_schema={
            "type": "object",
            "properties": {"target": {"type": "string", "maxLength": 500}},
            "required": ["target"],
            "additionalProperties": False,
        },
        argument_bindings=(ArgumentBinding("target"),),
    )
    adapter = _adapter(tmp_path, task)
    await adapter.connect()
    result = await adapter.execute(
        BoundOperation(task.capability_id, "process", idempotent=True),
        {"target": attack},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert result.success
    assert result.data["stdout_json"] == {"argument": attack}
    assert not marker.exists()


@pytest.mark.asyncio
async def test_process_timeout_nonzero_and_output_caps(tmp_path: Path) -> None:
    timeout_script = _script(tmp_path, "import time\ntime.sleep(10)\n", "timeout.py")
    timeout_task = _task(tmp_path, timeout_script, timeout_ms=20, terminate_grace_ms=20)
    timeout_adapter = _adapter(tmp_path, timeout_task)
    await timeout_adapter.connect()
    timed_out = await timeout_adapter.execute(
        BoundOperation(timeout_task.capability_id, "process", idempotent=True),
        {},
        ExecutionContext(uuid4(), timeout_ms=50),
        _ignore_progress,
    )
    assert timed_out.error_code is AdapterErrorCode.ADAPTER_TIMEOUT
    assert timed_out.data["timed_out"] is True

    output_script = _script(
        tmp_path,
        "import sys\nprint('x' * 1000)\nprint('y' * 1000, file=sys.stderr)\nraise SystemExit(7)\n",
        "output.py",
    )
    output_task = _task(tmp_path, output_script, max_stdout_bytes=32, max_stderr_bytes=24)
    output_adapter = _adapter(tmp_path, output_task)
    await output_adapter.connect()
    output = await output_adapter.execute(
        BoundOperation(output_task.capability_id, "process", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert output.error_code is AdapterErrorCode.PROCESS_EXIT_NONZERO
    assert output.data["truncated"] is True
    assert len(str(output.data["stdout"]).encode()) <= 32
    assert len(str(output.data["stderr"]).encode()) <= 24


def test_process_rejects_symlink_escape_and_world_writable(tmp_path: Path) -> None:
    trusted = tmp_path / "trusted"
    outside = tmp_path / "outside"
    trusted.mkdir()
    outside.mkdir()
    outside_script = _script(outside, "print('outside')\n")
    link = trusted / "linked.py"
    link.symlink_to(outside_script)
    task = _task(trusted, link)
    with pytest.raises(AdapterError, match="outside"):
        ProcessAdapter(
            {task.capability_id: task},
            allowed_executable_roots=(_SYSTEM_PYTHON_ROOT,),
            allowed_working_roots=(trusted,),
        )

    executable = _script(trusted, "#!/bin/sh\nexit 0\n", "bad-executable")
    executable.chmod(0o777)
    bad_task = _task(trusted, executable, executable=executable, trusted_file_arg_indexes=())
    with pytest.raises(AdapterError, match="writable"):
        ProcessAdapter(
            {bad_task.capability_id: bad_task},
            allowed_executable_roots=(trusted,),
            allowed_working_roots=(trusted,),
        )


def test_process_task_forbids_non_idempotent_retry_and_unsafe_env(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('ok')\n")
    with pytest.raises(ValueError, match="cannot retry"):
        _task(tmp_path, script, idempotent=False, retries=1)
    with pytest.raises(ValueError, match="unsafe"):
        _task(tmp_path, script, allowed_environment=("OPENAI_API_KEY",))


@pytest.mark.asyncio
async def test_process_rejects_unknown_task_and_invalid_arguments(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('ok')\n")
    task = _task(tmp_path, script)
    adapter = _adapter(tmp_path, task)
    await adapter.connect()
    unknown = await adapter.execute(
        BoundOperation("system.unknown", "process", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert unknown.error_code is AdapterErrorCode.UNSUPPORTED_OPERATION
    invalid = await adapter.execute(
        BoundOperation(task.capability_id, "process", idempotent=True),
        {"unexpected": True},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert invalid.error_code is AdapterErrorCode.INVALID_ARGUMENTS


@pytest.mark.asyncio
async def test_process_cancel_and_disconnect_stop_active_group(tmp_path: Path) -> None:
    script = _script(tmp_path, "import time\ntime.sleep(10)\n")
    task = _task(tmp_path, script, terminate_grace_ms=20)
    adapter = _adapter(tmp_path, task)
    await adapter.connect()
    action_id = uuid4()
    execution = asyncio.create_task(
        adapter.execute(
            BoundOperation(task.capability_id, "process", idempotent=True),
            {},
            ExecutionContext(action_id),
            _ignore_progress,
        )
    )
    await asyncio.sleep(0.05)
    cancellation = await adapter.cancel(action_id, "test")
    result = await execution
    assert cancellation.accepted
    assert result.error_code is AdapterErrorCode.EXECUTION_CANCELLED

    second_id = uuid4()
    second = asyncio.create_task(
        adapter.execute(
            BoundOperation(task.capability_id, "process", idempotent=True),
            {},
            ExecutionContext(second_id),
            _ignore_progress,
        )
    )
    await asyncio.sleep(0.05)
    await adapter.disconnect()
    stopped = await second
    assert stopped.error_code is AdapterErrorCode.EXECUTION_CANCELLED
    assert (await adapter.snapshot()).state["online"] is False


@pytest.mark.asyncio
async def test_process_minimal_environment_and_adapter_verification(tmp_path: Path) -> None:
    script = _script(
        tmp_path,
        "import json, os\nprint(json.dumps(sorted(os.environ)))\n",
    )
    task = _task(tmp_path, script, allowed_environment=("LANG",))
    adapter = ProcessAdapter(
        {task.capability_id: task},
        allowed_executable_roots=(_SYSTEM_PYTHON_ROOT,),
        allowed_working_roots=(tmp_path,),
        base_environment={"LANG": "C.UTF-8", "OPENAI_API_KEY": "must-not-leak"},
    )
    await adapter.connect()
    result = await adapter.execute(
        BoundOperation(task.capability_id, "process", idempotent=True),
        {},
        ExecutionContext(uuid4()),
        _ignore_progress,
    )
    assert result.success
    assert result.data["stdout_json"] == ["LANG"]
    verified = await adapter.verify(VerificationSpec(VerificationType.ADAPTER), {})
    assert verified.success
    unsupported = await adapter.verify(
        VerificationSpec(VerificationType.STATE_EQUALS, state_path="anything"), {}
    )
    assert not unsupported.success


def test_process_task_requires_strict_schema_and_bound_arguments(tmp_path: Path) -> None:
    script = _script(tmp_path, "print('ok')\n")
    with pytest.raises(ValueError, match="strict"):
        _task(
            tmp_path,
            script,
            argument_schema={"type": "object", "properties": {}},
        )


def test_no_process_api_accepts_generic_command_string() -> None:
    forbidden = {"run_shell", "execute_python", "execute_command", "run_script"}
    assert not forbidden.intersection(dir(ProcessAdapter))
