# Serial JSONL protocol v1

The gateway and ESP32 reference firmware exchange one UTF-8 JSON object per line. Frames larger
than the configured maximum are discarded. Every frame contains `v: 1`, a `type`, and `crc32`.
Command/response frames also contain the same non-negative `seq` and `request_id`.

```json
{"v":1,"type":"command","seq":42,"request_id":"uuid","operation":"set_servo_angle","args":{"angle_deg":45},"crc32":"..."}
```

```json
{"v":1,"type":"response","seq":42,"request_id":"uuid","ok":true,"result":{"angle_deg":45},"crc32":"..."}
```

```json
{"v":1,"type":"telemetry","state_revision":17,"state":{"online":true,"servo_angle_deg":45,"distance_m":1.2,"estop_latched":false},"crc32":"..."}
```

## Canonical CRC32

1. Remove the top-level `crc32` member.
2. Serialize strict JSON as UTF-8 with recursively sorted object keys.
3. Use compact separators (``,``, ``:``), no insignificant whitespace, and standard JSON string
   escaping. NaN and infinity are forbidden.
4. Calculate IEEE CRC32 over those bytes.
5. Encode the unsigned value as exactly eight lowercase hexadecimal characters.

CRC32 detects accidental corruption; it does not authenticate a hostile device or cable. Use a
physically controlled link or add an authenticated transport below this protocol where needed.

## Gateway behavior

- Partial reads are buffered until newline; oversized unterminated data is discarded until the
  next newline, preventing unbounded memory use.
- Invalid JSON, UTF-8, shape, version, or CRC is discarded and emits a bounded audit event.
- Responses must match both sequence and request ID. Late/unknown responses are audited and
  ignored; duplicate responses do not complete an action twice.
- Only idempotent operations may retry, and retry is bounded. Non-idempotent commands never retry
  automatically after an ambiguous timeout.
- Revisioned telemetry replaces state only when its device revision is newer.
- Heartbeat timeout marks the device offline. Reconnect uses bounded exponential backoff.
- Stop and E-Stop use the highest-priority writer queue. Queued commands cancelled before write
  are dropped, so stale actuator commands cannot run after a stop frame.
- Loss during active motion marks operations failed and causes the supervisor's independent stop
  path to be attempted; loss still cannot prove that physical motion stopped.

## Firmware behavior

The reference firmware supports `get_state`, `read_distance`, `set_led`, `set_servo_angle`,
`stop_all`, and `emergency_stop`. It rejects unknown operations, invalid CRC, missing fields, and
servo angles outside 0–180 degrees. A small request-ID cache prevents duplicate execution.
Hardware mode can reset the E-Stop latch only through a held physical reset input. The simulation
build optionally includes `simulation_reset_estop`; this operation is never registered as a GPT
tool or gateway API action.

The protocol does not carry PWM, PID values, raw GPIO addresses, torque, CAN frames, or trajectory
samples. Those belong to the local controller.
