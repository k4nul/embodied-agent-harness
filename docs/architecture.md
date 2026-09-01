# Architecture

## 목표와 경계

EAH는 비결정적인 자연어 해석과 결정론적인 실행 권한을 분리한다. AI Provider는 등록된 고수준 function tool 하나와 JSON 인수를 제안할 수 있지만 실행 권한은 없다. Capability Registry, Policy Engine, Confirmation Manager, Execution Supervisor와 Adapter가 신뢰 경계를 구성한다.

이 구조는 추가적인 소프트웨어 안전 경계이지 safety-rated controller가 아니다. Linux, Python, 네트워크와 OpenAI API는 hard real-time 계층이 아니므로 물리 E-Stop, 하드 리밋, 전류·토크 제한, watchdog과 충돌 방지는 MCU·PLC·ROS controller·drive에서 독립적으로 보장해야 한다.

## 의존 방향

```mermaid
flowchart TD
    EDGE[API / CLI / Voice] --> CMD[Command Service]
    CMD --> AGENT[Agent Planner]
    CMD --> REG[Capability Registry]
    CMD --> POLICY[Policy Engine + Confirmation]
    CMD --> EXEC[Execution Supervisor]
    AGENT --> REG
    POLICY --> REG
    EXEC --> REG
    EXEC --> ADAPTER[Device Adapter]
    CMD --> PERSIST[Persistence + Audit]
    EXEC --> PERSIST
    SAFETY[Safety Supervisor] --> EXEC
    SAFETY --> ADAPTER
    SAFETY -. Agent Planner를 우회 .-> AGENT
```

상위 계층은 하위 계층의 protocol과 typed domain model에 의존한다. Adapter는 API, CLI, AI Provider를 알지 못한다. Policy Engine은 모델의 자연어 설명이나 confidence를 입력으로 사용하지 않고 trusted manifest, validated arguments와 현재 `DeviceSnapshot`만 평가한다. Safety Supervisor는 Agent Planner와 독립적으로 Supervisor와 Adapter의 우선순위 제어 경로를 호출한다.

## 주요 구성 요소

### API, CLI, Voice

- `eah.api`: versioned HTTP endpoint, RFC 7807 형태 오류, Bearer 보호, body/audio 제한, SSE와 정적 UI를 제공한다.
- `eah.cli`: 동일한 application composition과 Command Service를 사용한다. CLI만의 우회 실행 경로는 없다.
- `eah.voice`: allowlisted MIME·크기와, 제공된 경우 선언된 길이를 검사하고 STT 결과를 text command pipeline으로 보낸다. 현재 multipart API는 media duration을 독립 분석하지 않으며 raw audio를 영구 저장하지 않는다.
- Stop matcher는 정규화된 전체 발화와 제한된 명령 패턴만 검사하며 일반 planner 호출 전에 실행된다.

### Command Service

`eah.runtime.service.CommandService`가 하나의 command lifecycle을 조율한다.

1. 입력과 idempotency key를 검증하고 `CommandEnvelope`와 audit event를 기록한다.
2. Stop/E-Stop fast path를 먼저 검사한다.
3. snapshot, session context와 device에 허용된 tool definitions를 Planner에 제공한다.
4. tool name과 arguments를 Registry로 다시 검증한다.
5. Policy를 평가하고 필요하면 Action을 `AWAITING_CONFIRMATION`으로 저장한다.
6. 허용된 Action만 Execution Supervisor에 전달한다.
7. 실제 `ExecutionResult`를 저장한 후 tool-disabled summarization을 수행한다.

최근 session text turn은 최대 5개로 제한한다. telemetry, snapshot 내부 문자열과 이전 대화는 untrusted data로 표시하고 길이를 제한한다. 이전 tool arguments나 confirmation을 암묵적으로 재사용하지 않는다.

### Agent Planner

`eah.agent`는 `AIProvider` protocol, deterministic `MockAIProvider`와 `OpenAIProvider`를 포함한다. Planner 결과는 `ToolCallOutcome`, `ClarificationOutcome`, `NoActionOutcome`, `RejectedOutcome`, `ProviderErrorOutcome` 중 하나다.

OpenAI Provider는 Responses API function tools만 사용한다. tool schema는 strict이고 parallel tool call을 비활성화한다. 미등록 tool, malformed JSON, 여러 tool call과 복합 state-changing 명령을 실행 후보로 내보내지 않는다. 모델 text가 완료를 주장해도 실제 Adapter result가 없으면 완료 상태가 되지 않는다. prompt 파일의 버전과 SHA-256은 Action에 기록한다.

### Capability Registry

`capabilities/*.yaml`은 의미, tool schema, risk, confirmation, named preconditions, execution과 verification을 정의한다. `devices/*.yaml`은 device adapter와 Capability-to-operation binding만 정의한다. Registry는 다음을 startup과 CLI validation에서 검사한다.

- API version, kind, ID/SemVer/tool name 형식
- Draft 2020-12 JSON Schema와 strict object 규칙
- 모든 numeric argument의 minimum/maximum
- risk/confirmation/verification enum과 named precondition
- 중복 ID, exact/normalized tool name collision
- unknown Capability binding과 adapter-operation mismatch
- expression, command, inline process runtime 설정

Manifest는 운영자가 관리하는 trusted local configuration이다. 그럼에도 잘못되거나 악성인 manifest가 startup을 통과하지 않도록 fail closed한다.

### Policy와 Confirmation

`eah.policy.PolicyEngine`은 Capability enabled 여부, device binding/identity, argument schema/range, idempotency/retry, per-device concurrency, state revision, online/E-Stop, named preconditions, risk와 deployment override를 순서대로 평가한다. 결과에는 decision, rule IDs, 이유, policy version, snapshot ID, Capability ID와 arguments digest가 포함된다.

Confirmation Manager는 random token 원문을 발급 응답에서 한 번만 반환하고 SHA-256 hash만 DB에 저장한다. token은 action/device/capability/arguments/policy에 묶이며 TTL, replay와 binding을 검사한다. consume 직전에 fresh snapshot으로 Policy를 다시 평가한다. 현재 구현은 state revision이 바뀌었다는 사실 자체보다 재평가 결과를 기준으로 허용/거부한다.

### Execution Supervisor

`eah.runtime.ExecutionSupervisor`는 device별 normal action을 직렬화하고 timeout, cancellation, progress, normalized result, verification, action transitions와 shutdown을 관리한다. 일반 우선순위는 다음과 같다.

1. emergency stop
2. stop all
3. cancellation
4. normal action

Stop과 E-Stop은 normal device lock 뒤에서 기다리지 않는다. Supervisor는 bound operation과 already-validated arguments만 Adapter에 전달한다. verification이 있는 Capability는 `VERIFYING` 상태를 반드시 거치며 Adapter failure, timeout, cancellation과 verification failure를 공통 error code로 정규화한다.

### Safety Supervisor

Safety Supervisor는 active Action을 취소/abort하고 Adapter의 `stop_all()` 또는 `emergency_stop()` high-priority method를 직접 호출한다. E-Stop은 latch를 남기고 audit event를 기록한다. reset function tool과 reset HTTP endpoint는 없다. 시뮬레이터에서만 development CLI의 명시적 `--simulator-only` 승인을 허용한다.

### Adapter

공통 protocol은 connect/disconnect, snapshot, execute, cancel, stop, E-Stop과 verify를 제공한다.

| Adapter | 역할 | 기본 상태 |
|---|---|---|
| Simulator | 상태·progress·cancel을 재현하고 CLI/server 간 상태·fault·Stop generation을 DB 옆 원자적 상태 파일로 공유 | `sim-01` 활성 |
| Process | trusted task registry의 allowlisted 실행만 수행 | diagnostics binding 활성 |
| Serial | canonical JSONL/CRC32/correlation/heartbeat/priority queue | 구현됨, 예제 device 비활성 |
| ROS 2 | service/action/topic transport, feedback/cancel bridge | 구현됨, 예제 device 비활성 |

기본 `build_context()`는 활성 simulator와 diagnostics process routing을 조립한다. Serial/ROS 실제 transport는 배포 composition과 장치별 설정이 추가로 필요하다. fake transport tests가 실제 하드웨어나 ROS graph 연결을 증명하지는 않는다.

## Domain과 상태

`CommandEnvelope`, `ActionRecord`, `DeviceSnapshot`, `PolicyDecision`, `ExecutionResult`는 Pydantic typed model이다. UUID와 timezone-aware UTC datetime을 사용하며 arguments는 canonical JSON SHA-256 digest로 bind한다.

Action transition은 명시적 table로 제한한다. terminal state에는 outgoing transition이 없고, confirmation에서 queue/execute로 이동할 때 valid confirmation과 policy revalidation guard가 필요하다. active state는 Safety Supervisor에 의해 `ABORTING → ABORTED`로 이동할 수 있다. 허용되지 않은 transition은 예외와 audit event 대상이다.

## Persistence와 감사 기록

SQLAlchemy 2.x async repository와 SQLite를 사용한다. connection마다 WAL, foreign keys, busy timeout을 적용하고 Alembic migration으로 sessions, command requests, actions, confirmations, audit events schema를 만든다.

Audit event는 전역 sequence와 `previous_hash`를 가진 append-only 논리 구조다. `event_hash`는 canonical JSON으로 직렬화한 sequence, event type, identifiers, actor, payload, created time과 previous hash의 SHA-256이다. `eah audit verify`는 sequence gap, previous hash와 event hash 불일치를 보고한다. 이 chain은 tamper-evident이며 전자서명, 외부 timestamp 또는 법적 부인 방지 수단은 아니다. DB 쓰기 권한을 가진 공격자는 chain 전체를 다시 계산할 수 있으므로 운영 환경에서는 append-only 외부 export와 별도 access control이 필요하다.

## Runtime composition과 shutdown

Application startup은 config를 검증하고 Registry, DB, audit, adapters, supervisors, providers와 services를 조립한다. `/health`는 process liveness만, `/ready`는 DB, Alembic revision/head exact match, Registry와 필수 simulator adapter 상태를 확인한다. 불일치 시 readiness는 HTTP 503으로 닫힌다. 외부 OpenAI 장애를 local safety readiness 조건으로 삼지 않는다.

종료 시 새 정상 Action 수락을 중지하고 active Action을 취소한 뒤 모든 Adapter에 `stop_all`, 제한 시간 내 disconnect, audit/DB 정리를 수행한다. 이 best-effort software shutdown만으로 전원 차단이나 물리 안전 상태를 보장할 수는 없다.

## Trust boundary 요약

| 입력 | 신뢰도 | 처리 |
|---|---|---|
| 사용자 text/transcript | untrusted | 길이 제한, Stop matcher 또는 Planner input |
| 모델 text/tool call | untrusted | outcome parsing, Registry/Pydantic/Policy 재검증 |
| telemetry/tool output | untrusted external data | typed/size 제한, system instruction으로 취급하지 않음 |
| Capability/device/process YAML | trusted operator input | strict schema와 security validation, startup fail closed |
| confirmation token | secret bearer value | hash 저장, TTL/binding/replay/revalidation |
| Adapter result | 실행 증거 후보 | normalized error와 explicit verification 필요 |

보안 가정과 잔여 위험은 [threat model](threat-model.md), 물리 계층의 책임은 [hardware safety](hardware-safety.md)를 참고한다.
