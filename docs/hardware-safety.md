# Hardware safety boundary

Embodied Agent Harness is not safety-certified, fail-proof, or an industrial safety controller.
It is an additional deterministic software boundary around high-level AI-selected capabilities.

Linux SBC scheduling, networking, OpenAI APIs, Python, SQLite, serial links, and ROS 2 are not
hard-real-time or safety-rated. A timeout, successful process exit, acknowledged ROS cancellation,
or serial response cannot by itself prove that an actuator is physically safe.

Every physical deployment must independently enforce, at the MCU, PLC, ROS controller, motor
drive, or suitable safety hardware:

- hard travel limits and safe mechanical stops;
- current, voltage, velocity, torque, and temperature limits;
- collision/obstacle handling and safe separation where applicable;
- heartbeat/watchdog behavior that transitions actuators to a safe state;
- high-priority stop separate from normal command processing;
- a physical E-Stop that removes or inhibits hazardous energy and latches;
- physical/manual reset with visibility of the hazard zone;
- startup, brownout, link-loss, and controller-fault safe states.

## Stop versus E-Stop

`stop_all` cancels current work and requests a local stop without creating a new latch. It may be
used by the local fast-path matcher for direct stop imperatives. `emergency_stop` bypasses the AI,
confirmation, normal execution queue, and ordinary device lock; it cancels work, calls every
adapter's emergency path, and latches state for audit and subsequent policy denial.

No GPT tool or HTTP endpoint can reset E-Stop. Simulator reset is a development-only CLI method
requiring an explicit flag. ESP32 hardware reset requires a held physical input. A deployment
adapter must verify its controller's physical reset state before the local CLI may clear the
gateway latch.

## Integration checklist

Before any controlled hardware test, document the safe operating envelope, verify physical stop
and E-Stop without the gateway, constrain speed/force/energy, isolate the test area, provide an
operator, validate every adapter failure mode, and test link/power loss. Start with read-only and
LED capabilities, then bounded motion at the lowest practical energy. Do not enable a capability
whose local controller cannot independently enforce its limits and safe-stop behavior.

Tamper-evident audit logs help investigation but are not electronic signatures or legal
non-repudiation. Software policy cannot replace a hazard analysis or applicable certification.
