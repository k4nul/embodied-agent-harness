# Adapter architecture

Adapters are the final trusted boundary below the registry, policy engine, and execution
supervisor. They never receive natural-language input and they cannot register capabilities.
`BoundOperation` is created from a validated local device binding; user/model output contributes
only arguments that already passed the capability schema and local policy.

All adapters implement the async contract in `eah.adapters.base`:

- `connect`, `disconnect`, and revisioned `snapshot`
- `execute` with a supervisor-owned action ID, timeout, and progress callback
- `cancel`, `stop_all`, and `emergency_stop` control paths
- deterministic post-execution `verify`
- normalized `AdapterErrorCode` values

The supervisor serializes ordinary actions per device. `stop_all` and `emergency_stop` do not
take that ordinary action lock: the simulator signals active tasks directly, ProcessAdapter
terminates process groups, SerialAdapter uses priority-zero frames, and Ros2Adapter cancels goals
then invokes a separate stop binding.

## SimulatorAdapter

`SimulatorAdapter` implements state, distance, LED, servo, stop, and E-Stop without hardware.
Servo motion emits several progress events and observes a per-action cancellation event between
steps. State is deep-copied and revisioned. Obstacle, readiness, servo health, online state, and
the E-Stop latch are checked locally. Verification supports equality and numeric tolerance.

Development hooks (`set_distance`, `set_obstacle`, `inject_failure`, and `reset_estop`) reject use
outside the development simulator. Reset also requires the explicit `simulator_only` CLI flag.
There is no reset capability or HTTP endpoint.

## ProcessAdapter

ProcessAdapter is a named-task runner, not a shell. There is no generic command or script API.
For each task, trusted local configuration fixes the executable, fixed arguments, working
directory, environment-name allowlist, schemas, output limits, timeout, idempotency, and retry
count. At adapter construction and immediately before every spawn it:

- resolves symlinks and requires the executable to remain below an explicit root;
- requires regular files and rejects group/world-writable executable or trusted script files;
- requires an allowlisted working directory;
- checks a strict Draft 2020-12 object schema;
- maps validated values to separately passed argv tokens through fixed argument bindings;
- passes only `LANG`, `LC_ALL`, `LC_CTYPE`, or `TZ` when explicitly allowed.

It uses `asyncio.create_subprocess_exec` with an absolute executable and
`start_new_session=True`. stdout and stderr are drained concurrently but retained only up to
their independent byte caps. Timeout/cancel sends SIGTERM to the whole process group, waits a
bounded grace period, then sends SIGKILL. Only a task marked idempotent can have retries, and the
only automatic retry condition is timeout. JSON stdout is exposed as a structured field in
addition to bounded text.

`system.run_diagnostics` maps to the repository-owned `tasks/run_diagnostics.py`. The model sees
only the empty tool argument schema; it never sees paths, environment, or subprocess settings.
The supervisor should translate the device binding `taskId` into `BoundOperation.name`.

## SerialAdapter

SerialAdapter is described in [serial-protocol.md](serial-protocol.md). `PySerialTransport` loads
the optional serial dependency only when activated. `FakeSerialTransport` exercises framing,
correlation, retries, reconnect, heartbeat, telemetry, cancellation, and priority stop behavior
without a serial device.

## Ros2Adapter

Ros2Adapter is described in [ros2-integration.md](ros2-integration.md). The core package never
imports `rclpy` eagerly. `FakeRos2Transport` is the default CI integration seam.

These adapters add software containment; they are not hard-real-time or safety-rated controls.
See [hardware-safety.md](hardware-safety.md).
