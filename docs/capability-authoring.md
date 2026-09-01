# Capability authoring

Capability는 모델이 선택할 수 있는 고수준 기능의 **신뢰된 로컬 정의**다. API나 모델이 runtime에 Capability, executable 또는 binding을 등록하는 기능은 없다. 변경은 운영자 code review, Registry validation, simulator test와 controlled deployment를 거쳐야 한다.

## 정의와 binding을 분리하는 이유

- `capabilities/*.yaml`: 기능의 의미, model tool schema, risk, policy, timeout/idempotency와 verification을 정의한다.
- `devices/*.yaml`: device ID, adapter 설정과 Capability-to-operation binding을 정의한다.
- `config/process-tasks.yaml`: Process Adapter만을 위한 executable, fixed args, working directory, 환경과 출력 제한을 정의한다. 이 정보는 model tool에 노출하지 않는다.

같은 Capability를 simulator, serial과 ROS 2 장치에 서로 다른 operation으로 bind할 수 있다. 반대로 executable path 같은 실행 세부 사항을 Capability나 device binding에 넣으면 Registry가 거부한다.

## 작성 절차

1. 기존 고수준 Capability로 표현할 수 있는지 확인한다. raw GPIO/PWM/CAN frame, PID output, torque 또는 trajectory sample tool은 만들지 않는다.
2. `capabilities/<capability-id>.yaml`을 추가하고 최소 권한의 strict schema, 정확한 risk와 named preconditions를 정의한다.
3. 대상 `devices/*.yaml`에 adapter가 지원하는 operation binding을 추가한다.
4. Adapter가 operation과 로컬 range/interlock를 구현하는지 확인한다. model schema만 안전 경계로 사용하지 않는다.
5. positive, invalid-schema/range, unsafe-state, confirmation, cancellation, verification과 Stop/E-Stop tests를 추가한다.
6. 아래 명령을 실행하고 review한다.

```bash
uv run eah capabilities validate
uv run eah capabilities show device.set_servo_angle
uv run pytest tests/unit/test_registry.py tests/unit/test_policy.py
make verify
```

## Capability manifest 예제

```yaml
apiVersion: eah/v1
kind: Capability
metadata:
  id: device.set_servo_angle
  version: 1.0.0
  displayName: Set servo angle
spec:
  description: Move the configured servo to an absolute safe angle.
  riskLevel: MOTION
  enabled: true
  tool:
    name: device_set_servo_angle
    parameters:
      type: object
      properties:
        angle_deg:
          type: number
          minimum: 0
          maximum: 180
      required:
        - angle_deg
      additionalProperties: false
  policy:
    confirmation: ALWAYS
    preconditions:
      - device.online
      - device.estop_released
      - device.controller_ready
      - device.obstacle_clear
      - device.servo_healthy
  execution:
    timeoutMs: 10000
    cancellable: true
    idempotent: true
    retries: 0
  verification:
    type: STATE_TOLERANCE
    statePath: servo.angle_deg
    expectedFromArgument: angle_deg
    tolerance: 2.0
```

### 식별자와 version

- `apiVersion`은 현재 `eah/v1`, `kind`는 `Capability`만 허용한다.
- ID는 소문자로 시작하고 namespace separator(`.`, `_`, `-`)가 포함된 형식이다. 예: `device.set_led`.
- `metadata.version`은 SemVer다.
- tool name은 영문자로 시작하는 최대 64자의 영숫자/underscore이며 OpenAI에 노출되는 이름이다.
- exact tool name과 lowercase/sanitized normalized name이 다른 Capability와 충돌하면 안 된다.

### Strict tool schema

root는 JSON Schema Draft 2020-12 object여야 한다.

- 모든 object에 `additionalProperties: false`를 둔다.
- `properties`와 `required`를 항상 명시한다. strict mode에서는 모든 property가 `required`에 있어야 한다.
- optional 값은 property를 빼는 방식이 아니라 `type: [string, "null"]`처럼 null을 포함하고 required에 둔다.
- 모든 `number`/`integer`에 `minimum`과 `maximum`을 둔다.
- 가능한 경우 free-form string 대신 `enum`, `maxLength` 같은 유한 제약을 사용한다.
- `$ref`와 `$dynamicRef`는 Registry 경계 단순화를 위해 허용하지 않는다.
- schema에 path, shell command, Python code, environment 또는 working directory를 받는 필드를 만들지 않는다.

예를 들어 nullable mode는 다음과 같이 작성한다.

```yaml
parameters:
  type: object
  properties:
    mode:
      type:
        - string
        - "null"
      enum:
        - gentle
        - normal
        - null
  required:
    - mode
  additionalProperties: false
```

JSON Schema validation은 입력 형식만 보장한다. physical safe range, velocity/current/torque limit와 device state interlock는 Adapter와 local controller에서도 검사해야 한다.

## Risk와 confirmation 선택

| 값 | 사용 기준 | 기본 confirmation |
|---|---|---|
| `READ_ONLY` | 상태를 바꾸지 않는 bounded 조회 | 일반적으로 `NEVER` |
| `LOW_RISK` | LED처럼 국소적이고 비운동성 상태 변경 | `NEVER` 또는 deployment 강제 |
| `MOTION` | actuator 움직임 | `ALWAYS` 권장, 기본 policy도 확인 요구 |
| `HAZARDOUS` | 중대한 위해 가능 | `EXTERNAL_ONLY`; 현재 MVP 실행 불가 |

Confirmation 값은 `NEVER`, `CONDITIONAL`, `ALWAYS`, `EXTERNAL_ONLY`다. `MOTION` manifest가 `NEVER`여도 deployment의 `allowMotionWithoutConfirmation` 기본값은 false라 확인을 요구한다. 현재 servo manifest는 명시적으로 `ALWAYS`이므로 deployment override로 확인을 끌 수 없다.

## Named precondition

지원하는 precondition ID는 다음으로 고정되어 있다.

- `device.online`
- `device.estop_released`
- `device.controller_ready`
- `device.obstacle_clear`
- `device.servo_healthy`
- `device.distance_sensor_healthy`
- `device.localization_valid`

`condition: "state.distance > 10"` 같은 문자열 표현식, Python, `eval`은 금지된다. 새 precondition이 필요하면 typed `DeviceSnapshot` 의미와 deterministic handler를 code로 추가하고 Registry/Policy tests를 작성한다. 외부 telemetry 문자열을 expression으로 평가하지 않는다.

## Execution 규칙

- `timeoutMs`: 양수이며 Supervisor/Adapter timeout의 상한으로 사용한다.
- `cancellable`: Adapter가 cancel을 지원해야 하는지 명시한다.
- `idempotent`: 동일 arguments 재시도가 side effect를 추가하지 않는지 보수적으로 판단한다.
- `retries`: 0~5. 0이 아닌 경우 `idempotent: true`가 필수다.

모델 또는 API timeout 때문에 action 실행 후 동일 action을 자동 재계획하거나 재실행하지 않는다. Process/Serial의 제한적 retry도 trusted capability/task가 idempotent일 때만 허용한다.

## Verification

| Type | 필수 필드 | 의미 |
|---|---|---|
| `NONE` | 비교 필드 없음 | 추가 검증이 필요 없는 bounded read |
| `STATE_EQUALS` | `statePath`와 `expectedFromArgument` 또는 `expectedValue` 중 하나 | 실행 후 snapshot 값 일치 |
| `STATE_TOLERANCE` | `statePath`, `expectedFromArgument`, `tolerance` | numeric target 오차 범위 |
| `ADAPTER` | 비교 필드 없음 | Adapter-specific structured verification |

`statePath`는 known structured state의 점 표기 경로다. verification argument는 tool schema에 실제로 존재해야 한다. verification이 있는 Capability는 Action state machine에서 `VERIFYING`을 거치며 실패 시 `SUCCEEDED`가 될 수 없다.

## Device binding

Simulator와 Serial binding은 Adapter의 high-level operation만 지정한다.

```yaml
apiVersion: eah/v1
kind: Device
metadata:
  id: my-sim-01
  displayName: Integration simulator
spec:
  enabled: true
  adapter:
    type: simulator
    enabled: true
    settings:
      operationDelayMs: 50
  capabilities:
    - capabilityId: device.set_servo_angle
      binding:
        operation: set_servo_angle
```

현재 allowlist는 다음과 같다.

| Adapter | 허용 operation/type |
|---|---|
| `simulator` | `get_state`, `read_distance`, `set_led`, `set_servo_angle`, `stop_all` |
| `serial` | `get_state`, `read_distance`, `set_led`, `set_servo_angle`, `stop_all` |
| `process` | `run_task` |
| `ros2` | `ros2_service`, `ros2_action`, `ros2_topic_publish` |

binding은 inline `condition`, `expression`, `python`, `command`, `script`, `eval`, `exec`, `shell`을 포함할 수 없다. adapter가 지원하지 않는 operation, unknown Capability와 duplicate binding은 Registry가 거부한다.

## Process task 등록

Process Capability binding은 실행 세부 사항 대신 matching trusted `taskId`만 가진다.

```yaml
- capabilityId: system.run_diagnostics
  binding:
    adapterType: process
    operation: run_task
    taskId: system.run_diagnostics
```

실제 runtime 설정은 별도 파일에 둔다.

```yaml
tasks:
  system.run_diagnostics:
    executable: uv
    fixedArgs:
      - run
      - --no-sync
      - python
      - tasks/run_diagnostics.py
    trustedFileArgIndexes:
      - 3
    workingDirectory: .
    timeoutMs: 10000
    terminateGraceMs: 500
    maxStdoutBytes: 65536
    maxStderrBytes: 65536
    allowedEnvironment:
      - LANG
      - LC_ALL
    idempotent: true
```

현재 YAML composition loader는 Capability schema를 process argument schema로 사용하지만 dynamic argument-to-argv mapping을 YAML에서 읽지 않는다. 따라서 기본 등록 절차는 `system.run_diagnostics`처럼 **인수가 없는 named task**에 한정한다. 인수가 필요한 task는 trusted application composition에서 explicit `ArgumentBinding`을 code review와 tests로 추가해야 하며, user/model 문자열을 하나의 command line으로 조합하면 안 된다.

Loader는 `uv`를 trusted local executable로 resolve하고 executable parent를 allowlist root로 사용한다. working directory는 project root 아래여야 하며 `trustedFileArgIndexes`의 fixed argument는 project-relative path로 resolve한다. 허용 환경은 `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ` 중 필요한 최소 집합만 사용한다. executable/file은 regular file, root containment와 writable permission을 검사한다.

## ROS 2 binding

ROS binding에는 endpoint와 interface, trusted argument mapping/static message를 둔다. `devices/ros2-example.yaml`의 `eah_demo_interfaces`는 의미적 contract 예시이며 이 저장소가 ROS interface package를 빌드하거나 설치하지는 않는다. 실제 배포는 동일 의미의 installed interface와 fake transport 외 실제 graph integration test가 필요하다.

## Review checklist

- [ ] Capability가 사용자 의도의 단일 고수준 동작인가?
- [ ] raw hardware/control loop/command/path를 노출하지 않는가?
- [ ] schema가 strict이고 numeric bounds가 physical controller보다 넓지 않은가?
- [ ] risk, confirmation과 named preconditions가 보수적인가?
- [ ] device binding과 Adapter operation이 정확한가?
- [ ] Adapter와 controller가 arguments/state를 다시 검사하는가?
- [ ] timeout, cancel, idempotency와 retry 의미가 일치하는가?
- [ ] verification이 실제 success condition을 확인하는가?
- [ ] Stop/E-Stop이 normal lock/queue를 우회하는가?
- [ ] Registry, Policy, Adapter, security와 end-to-end tests가 추가되었는가?
