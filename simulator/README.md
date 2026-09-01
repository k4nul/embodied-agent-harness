# Simulator

`SimulatorAdapter`는 하드웨어와 OpenAI key 없이 Registry → Policy → Confirmation → Supervisor → Adapter → Verification → Audit 전체 흐름을 검증하기 위한 deterministic in-memory device다. 물리 timing, motor dynamics, transport loss 또는 stop distance를 모델링하지 않으며 실제 하드웨어 안전 검증을 대체하지 않는다.

## 기본 device와 state

`devices/simulator.yaml`의 `sim-01`이 기본 활성 device다.

```json
{
  "online": true,
  "controller_ready": true,
  "estop_latched": false,
  "motion_state": "IDLE",
  "led": {"on": false},
  "servo": {"angle_deg": 90.0, "healthy": true},
  "distance_sensor": {"distance_m": 1.2, "healthy": true},
  "obstacle_clear": true,
  "state_revision": 1
}
```

snapshot은 deep copy라 caller가 내부 state를 직접 변경할 수 없다. state가 실제로 바뀔 때 revision을 증가시킨다.

## 지원 operation

| Operation | 동작 |
|---|---|
| `get_state` | structured state copy 반환 |
| `read_distance` | healthy sensor의 metre 값 반환 |
| `set_led` | boolean LED state 변경과 100% progress 발생 |
| `set_servo_angle` | 0~180도 absolute target, 여러 progress step, cancel 지원 |
| `stop_all` | active cancel event 설정, motion을 `IDLE`로 전환, latch하지 않음 |
| `emergency_stop` | active cancel event 설정, motion `STOPPED`, E-Stop latch |

Adapter도 Policy와 별도로 type/range, online, controller readiness, E-Stop, obstacle와 sensor/servo health를 검사한다. E-Stop latch 상태에서는 LED를 포함한 state change를 거부한다. obstacle은 servo motion을 거부하지만 non-motion LED operation은 직접 Adapter 수준에서는 허용한다.

## Servo progress, cancel과 verification

기본 device manifest의 `operationDelayMs: 50`이 application composition에서 simulator step delay가 된다. servo는 기본 5 step으로 현재 각도와 target 사이를 선형 보간하며 각 step마다 percent와 observed angle을 SSE progress로 보낸다. Action cancel, Stop 또는 E-Stop이 cancel event를 설정하면 execution은 `EXECUTION_CANCELLED`로 종료되고 motion state를 정리한다.

Capability verification:

- LED: `led.on`이 `state` argument와 같은지 `STATE_EQUALS`
- Servo: `servo.angle_deg`가 `angle_deg`의 ±2도인지 `STATE_TOLERANCE`
- Stop: `motion_state == IDLE`

verification fault는 execution state를 되돌리지 않고 Action을 `FAILED`/`VERIFICATION_FAILED`로 만든다. 실제 장치도 verification failure 후 별도 safe-state 대응 정책이 필요하다.

## 전체 데모

가장 유용한 simulator entrypoint는 하나의 long-lived application context에서 전체 시나리오를 실행하는 명령이다.

```bash
uv run eah demo
```

다음을 검증한다.

1. 상태 조회
2. LED on과 verification
3. 거리 조회
4. servo 45도 요청과 confirmation 전 state 불변
5. confirmation 후 progress, target state와 verification
6. allowlisted diagnostics process
7. active long motion 중 Stop fast path와 abort/cancel
8. E-Stop fast path와 latch
9. latch 이후 motion 거부
10. audit hash chain

어느 assertion이든 실패하면 nonzero exit code다. 실행 후 context가 종료되므로 simulator state는 process와 함께 사라지지만 SQLite Action/Audit 기록은 configured DB에 남는다.

## CLI 개발 hook

```bash
uv run eah simulator state sim-01
uv run eah simulator set-distance sim-01 0.15
uv run eah simulator set-obstacle sim-01 true
uv run eah simulator inject-failure sim-01 execution
uv run eah simulator inject-failure sim-01 timeout
uv run eah simulator inject-failure sim-01 verification
uv run eah safety reset-estop sim-01 --simulator-only
```

각 CLI 명령은 새 `ApplicationContext`를 만들지만 simulator state, one-shot fault, Stop generation과 E-Stop latch는 SQLite DB 파일 옆의 권한 `0600` 상태 파일과 lock file을 통해 process 간 공유된다. 다음 CLI 실행이나 이미 실행 중인 server는 snapshot 시 최신 값을 다시 읽고, 실행 중 servo도 외부 Stop/E-Stop generation을 확인한다. `eah demo`는 반복 가능한 smoke test를 위해 이 persistent state를 사용하지 않는다. production mode에서는 fault injection이 거부되며 reset HTTP endpoint는 존재하지 않는다.

이 제약 때문에 다음 두 명령은 첫 명령의 0.15 값을 두 번째 명령에서 관찰하지 않는다.

```bash
uv run eah simulator set-distance sim-01 0.15
uv run eah simulator state sim-01
```

## Fault injection

fault는 development `SimulatorConfig`에서만 허용하며 등록 후 한 번 소비된다.

| Fault | 다음 동작 |
|---|---|
| `execution` | 다음 execute가 `EXECUTION_FAILED` |
| `timeout` | 다음 execute가 context timeout보다 오래 대기해 `ADAPTER_TIMEOUT` |
| `verification` | 다음 verify가 failure 반환 |

unknown fault, negative distance와 production environment mutation은 예외로 거부한다. `production_fault_injection` setting은 현재 SimulatorAdapter composition에서 fault injection을 활성화하지 않으며 production override로 간주하면 안 된다.

## E-Stop reset 제한

`emergency_stop()`은 latch하고 controller readiness가 없는 state-changing execution을 막는다. reset은 다음 조건을 모두 만족해야 한다.

- Simulator config environment가 정확히 `development`
- local Typer CLI 명령
- 명시적인 `--simulator-only` option

API, UI, GPT function tool과 serial command에는 reset 경로가 없다. production simulator도 `--simulator-only`를 거부한다. 실제 장치는 물리 reset 상태를 확인하는 site-specific Adapter/local controller workflow가 필요하다.

## Focused tests

```bash
uv run pytest tests/unit/test_simulator_adapter.py
uv run pytest tests/unit/test_execution_supervisor.py
uv run pytest tests/integration/test_command_service.py
uv run eah demo
```

tests는 LED/distance, progress/cancel, obstacle/E-Stop/reset restriction, timeout/verification fault, snapshot copy, invalid operation/argument, Stop priority와 end-to-end confirmation/safety flow를 검사한다.
