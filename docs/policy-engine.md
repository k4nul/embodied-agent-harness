# Policy Engine

## 목적

Policy Engine은 모델이 제안한 Capability를 실행해도 되는지 **결정론적으로** 판단한다. 모델 prompt, 자연어 explanation 또는 confidence는 안전 판단에 사용하지 않는다. 입력은 trusted Registry, validated tool arguments, selected device의 typed snapshot, deployment policy와 Action context다.

Policy Engine은 물리 안전장치의 대체물이 아니다. snapshot 이후 상태 변화와 gateway/transport 실패가 가능하므로 Adapter와 MCU·PLC·ROS controller가 command 수신 시 local interlock와 hard limits를 다시 적용해야 한다.

## 입력과 출력

`PolicyEngine.evaluate()`의 논리 입력은 다음과 같다.

- `capability_id`
- untrusted `arguments` object
- current `DeviceSnapshot`
- selected `device_id`
- `PolicyContext`
  - confirmation validity
  - active action IDs
  - duplicate idempotency 여부
  - retry attempt
  - optional expected state revision

출력 `PolicyDecision`은 다음을 포함한다.

- `decision`: `ALLOW`, `DENY`, `REQUIRE_CONFIRMATION`, `REQUIRE_EXTERNAL_APPROVAL`
- 평가된 `rule_ids`
- 짧은 human-readable reason
- timezone-aware UTC `evaluated_at`
- `policy_version`
- `state_snapshot_id`
- `capability_id`
- canonical validated arguments의 SHA-256 `arguments_digest`

Decision은 실행 명령이 아니다. `ALLOW` 이후에도 Action state guard, Supervisor와 Adapter check, timeout과 verification이 남아 있다.

## 평가 순서

Policy는 fail closed하며 다음 순서로 평가한다.

```mermaid
flowchart TD
    A[Capability ID + arguments + snapshot] --> K{등록된 Capability인가}
    K -->|아니오| DENY[DENY]
    K --> E{Capability와 device가 enabled인가}
    E -->|아니오| DENY
    E --> B{device binding과 snapshot identity가 맞는가}
    B -->|아니오| DENY
    B --> J{JSON Schema와 numeric range가 유효한가}
    J -->|아니오| DENY
    J --> I{idempotency와 retry가 안전한가}
    I -->|아니오| DENY
    I --> C{normal action concurrency와 revision이 유효한가}
    C -->|아니오| DENY
    C --> S{online / E-Stop / named preconditions}
    S -->|실패| DENY
    S --> H{HAZARDOUS 또는 EXTERNAL_ONLY인가}
    H -->|예| EXT[REQUIRE_EXTERNAL_APPROVAL]
    H --> R{manifest risk/confirmation과 deployment override}
    R -->|확인 필요, 아직 없음| CONF[REQUIRE_CONFIRMATION]
    R -->|모두 만족| ALLOW[ALLOW]
```

### 1. Registry와 deployment

- unknown Capability는 `registry.capability_known`으로 거부한다.
- manifest 또는 deployment에서 disabled인 Capability와 device/adapter를 거부한다.
- selected device에 exact Capability binding이 있어야 한다.
- snapshot의 `device_id`가 selected device와 일치해야 한다.

### 2. Argument 검증

Registry가 Draft 2020-12 tool schema를 다시 적용한다. wrong type, missing/extra property와 numeric range 오류는 `arguments.schema_and_range`에서 거부한다. 성공한 validated mapping으로 arguments digest를 다시 계산한다. JSON Schema가 유효해도 이후 상태·risk 검사를 생략하지 않는다.

### 3. Idempotency, retry와 concurrency

- 이미 존재하는 idempotency key를 새 Policy context로 평가하면 거부한다. Command Service의 정상 replay 경로는 저장된 device/text/locale/source와 명시적 session이 일치할 때만 기존 Action/response를 반환하며, payload가 다르면 `IDEMPOTENCY_KEY_CONFLICT`로 거부한다.
- `retry_attempt > 0`은 Capability가 `idempotent: true`일 때만 허용한다.
- device에 active normal Action이 있으면 새 normal Action을 거부한다.
- `device.stop_all`은 이 concurrency guard를 우회해 priority path로 진행한다.
- `expected_state_revision`이 주어지면 current revision과 exact match여야 한다.

### 4. Device 상태와 named precondition

일반 Capability는 device online이어야 한다. state-changing Capability는 E-Stop latch 상태에서 거부한다. manifest의 precondition은 closed handler registry에서만 평가한다.

| Precondition | 검사 |
|---|---|
| `device.online` | snapshot online |
| `device.estop_released` | E-Stop이 latch되지 않음 |
| `device.controller_ready` | controller ready |
| `device.obstacle_clear` | obstacle clear |
| `device.servo_healthy` | servo healthy |
| `device.distance_sensor_healthy` | distance sensor healthy |
| `device.localization_valid` | localization valid |

YAML expression이나 user/telemetry 문자열을 평가하지 않는다. `device.stop_all`은 stale/offline 상태 때문에 software stop 시도가 막히지 않도록 online과 E-Stop의 일반 check를 우회하며, Adapter는 best-effort stop을 시도하고 결과를 기록한다.

## Risk와 confirmation 결정

### READ_ONLY

precondition을 만족하면 일반적으로 자동 실행한다. read-only라고 해서 offline, sensor unhealthy 또는 binding 오류를 무시하지 않는다.

### LOW_RISK

valid arguments와 상태를 만족하면 실행한다. deployment의 `force_confirmation` 집합으로 특정 Capability confirmation을 강제할 수 있다.

### MOTION

기본적으로 confirmation을 요구한다. `allow_motion_without_confirmation` 기본값은 false다. 다만 manifest가 `confirmation: ALWAYS`이면 deployment에서 motion auto-allow를 켜도 confirmation을 제거할 수 없다. 현재 `device.set_servo_angle`이 이 경우다.

### HAZARDOUS

`REQUIRE_EXTERNAL_APPROVAL`을 반환한다. `confirmation_valid=True`나 일반 HTTP/voice confirmation으로 `ALLOW`가 되지 않는다. external approval interface가 없는 현재 MVP는 실행하지 않는다. `EXTERNAL_ONLY` confirmation도 동일하다.

## Confirmation lifecycle

```mermaid
sequenceDiagram
    participant C as Command Service
    participant P as Policy Engine
    participant M as Confirmation Manager
    participant DB as SQLite
    participant U as User
    participant E as Execution Supervisor

    C->>P: evaluate(fresh snapshot, confirmation_valid=false)
    P-->>C: REQUIRE_CONFIRMATION + digest + policy version
    C->>M: issue(exact action/device/capability/digest/version/revision)
    M->>DB: token hash + binding + expiry 저장
    M-->>U: raw one-time token 한 번 반환
    U->>C: action ID + token
    C->>P: fresh snapshot/active actions로 재평가
    P-->>C: ALLOW 또는 DENY
    alt ALLOW
        C->>M: consume(token, exact binding, revalidated=true)
        M->>DB: unused row를 atomic used_at update
        M-->>C: receipt
        C->>E: execute with confirmation/policy state guard
    else DENY
        C-->>U: POLICY_REVALIDATION_FAILED
    end
```

### Token 보안 속성

- `secrets.token_urlsafe(32)`로 생성한다.
- raw token은 challenge response에서만 반환하고 DB에는 optional pepper가 적용된 SHA-256 hash를 저장한다.
- 기본 TTL은 top-level `confirmation_ttl_seconds: 60`이다.
- action ID, device ID, Capability ID, arguments digest와 policy version에 binding한다.
- status가 더 이상 `AWAITING_CONFIRMATION`이 아니면 replay로 거부한다.
- DB row의 `used_at`을 조건부 atomic update하고 in-process consume lock으로 동시 사용을 직렬화한다.
- token format, unknown token, expiry, reuse, binding mismatch, policy version change와 missing revalidation을 구분된 error code로 거부한다.
- raw token을 application/audit log에 기록하지 않는다.

### State revision 변경

confirmation 제출 시 Command Service는 새 snapshot과 active Action을 얻고 `confirmation_valid=true`로 Policy를 다시 평가한다. offline, E-Stop, obstacle, unhealthy 또는 concurrency 문제가 새로 생기면 Action을 거부한다. issue 시점과 revision이 달라도 새 상태가 모두 안전하면 Confirmation Manager receipt에 `state_changed_since_issue=true`를 남기고 실행할 수 있다. 즉 **revision 변경은 무조건 실행 거부가 아니라 fresh revalidation을 강제하는 신호**다. 특정 workflow가 exact revision match를 요구하면 `PolicyContext.expected_state_revision` guard를 사용해야 한다.

## Deployment 설정

기본 YAML:

```yaml
confirmation_ttl_seconds: 60
policy:
  allow_motion_without_confirmation: false
  force_confirmation: []
```

환경 변수는 nested delimiter `__`를 사용한다. 예:

```bash
export EAH_POLICY__ALLOW_MOTION_WITHOUT_CONFIRMATION=false
export EAH_CONFIRMATION_TTL_SECONDS=60
```

`force_confirmation` 같은 collection 값은 Pydantic Settings가 해석할 JSON 형식으로 주입하거나 deployment YAML을 사용하는 편이 명확하다. 현재 application composition은 `allow_motion_without_confirmation`과 `force_confirmation`을 `PolicyConfig`에 전달한다. `conditional_confirmation_capabilities`, `disabled_capabilities`와 custom `policy_version`은 core PolicyConfig가 지원하지만 기본 YAML composition에 노출된 deployment setting은 아니다.

## Policy version 변경

기본 version은 `eah-policy-v1`이다. confirmation token은 issue 당시 version에 binding된다. version이 달라지면 기존 token은 `CONFIRMATION_POLICY_VERSION_CHANGED`로 거부되어야 한다. 운영자가 policy semantics를 바꿀 때는 version도 갱신하고 outstanding confirmations를 폐기하는 배포 절차를 사용한다. 현재 version을 deployment YAML에서 직접 설정하려면 composition code 변경이 필요하므로 완료되지 않은 기능으로 가정하면 안 된다.

## Rule IDs와 운영 해석

Decision의 `rule_ids`는 평가 순서에 따라 통과/실패 rule을 포함한다. 대표 값:

- `deployment.capability_enabled`
- `registry.device_binding`
- `state.device_identity`
- `arguments.schema_and_range`
- `action.idempotency_unique`
- `action.retry_idempotent_only`
- `action.per_device_serialization`
- `state.revision_current`
- `state.device_online`
- `safety.estop_released`
- `precondition.<id>`
- `risk.external_approval_only`
- `confirmation.required`
- `policy.allow`

API 문제 응답과 Action audit에서 rule IDs와 reason을 조사할 수 있다. reason은 operator 설명용이며 안정적인 machine API로 parsing하지 말고 `decision`, `error_code`, `rule_ids`를 사용한다.

## 테스트 기준

```bash
uv run pytest tests/unit/test_policy.py tests/unit/test_confirmation.py
uv run pytest tests/unit/test_state_machine.py tests/integration/test_command_service.py
```

필수 회귀 범위는 read-only/low-risk allow, motion confirmation, hazardous external-only, offline/E-Stop/unhealthy/obstacle/range deny, idempotency/retry/concurrency, revision guard, expiry/replay/hash/binding/policy change/revalidation과 confirmation 이후 Action state guard다.
