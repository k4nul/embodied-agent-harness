# Embodied Agent Harness

> **English summary:** A policy-enforced execution gateway that turns text or push-to-talk input into one trusted, high-level device capability. GPT may select a registered function and produce structured arguments; deterministic local code owns validation, confirmation, execution, cancellation, verification, emergency stop, and tamper-evident audit records. The default stack runs offline with Mock AI and a simulator.

`embodied-agent-harness`(`eah`)는 자연어 요청을 로봇·임베디드 장치·허용된 로컬 작업으로 연결하는 범용 실행 하네스다. 단순한 음성 챗봇과 달리 모델의 답변을 실행 사실로 간주하지 않는다. 모델은 사전에 등록된 고수준 Capability 하나를 선택하고 구조화된 인수만 제안한다. 로컬 Registry, Policy Engine, Execution Supervisor와 Adapter가 실제 실행 여부와 결과를 결정한다.

> [!WARNING]
> 이 프로젝트는 safety-certified, fail-proof 또는 산업 안전 인증 시스템이 아니다. Linux SBC, 네트워크, OpenAI API와 Python runtime은 hard real-time 또는 safety-rated controller가 아니다. 하드 리밋, 전류·토크 제한, 충돌 방지, watchdog과 물리 E-Stop은 MCU·PLC·ROS controller·모터 드라이버 같은 로컬 제어 계층에서 독립적으로 보장해야 한다. EAH Policy Engine은 추가적인 소프트웨어 안전 경계이며 물리 안전장치를 대체하지 않는다.

## 핵심 실행 흐름

```mermaid
flowchart LR
    U[사용자 텍스트 또는 Push-to-talk] --> STT[선택적 Speech-to-Text]
    STT --> FAST{로컬 Stop matcher}
    U --> FAST
    FAST -->|일반 명령| PLAN[AI Provider<br/>고수준 도구 하나 선택]
    PLAN --> REG[Capability Registry<br/>도구와 인수 재검증]
    REG --> POLICY[Deterministic Policy Engine]
    POLICY --> CONFIRM[필요 시 1회용 확인]
    CONFIRM --> EXEC[Execution Supervisor]
    POLICY -->|확인 불필요| EXEC
    EXEC --> ADAPTER[Simulator / Process / Serial / ROS 2]
    ADAPTER --> VERIFY[로컬 결과 검증]
    VERIFY --> AUDIT[(SQLite + Audit hash chain)]
    AUDIT --> RESULT[API / CLI / UI 결과]
```

GPT에 노출되는 것은 `device.get_state`, `device.read_distance`, `device.set_led`, `device.set_servo_angle`, `device.stop_all`, `system.run_diagnostics`의 목적과 strict JSON Schema뿐이다. 실행 파일 경로, working directory, 환경 변수, subprocess 설정, raw GPIO/PWM/CAN/PID 인터페이스는 노출하지 않는다. generic shell, 임의 Python, 실행 파일 등록 API도 제공하지 않는다.

## Policy와 confirmation

```mermaid
flowchart TD
    A[Tool call 후보] --> B[Registry에서 이름과 JSON 인수 검증]
    B -->|미등록·형식·범위 오류| D[DENY / REJECTED]
    B --> C[현재 device snapshot 획득]
    C --> P[enabled·binding·online·E-Stop·precondition·동시성·revision 검사]
    P -->|실패| D
    P -->|HAZARDOUS 또는 EXTERNAL_ONLY| X[REQUIRE_EXTERNAL_APPROVAL<br/>MVP에서는 실행 불가]
    P -->|READ_ONLY / 허용된 LOW_RISK| Q[QUEUE]
    P -->|MOTION 또는 강제 확인| T[1회용 token 발급<br/>DB에는 hash만 저장]
    T --> U2[사용자가 token 제출]
    U2 --> V{만료·재사용·action/device/<br/>arguments/policy binding 검사}
    V -->|실패| D
    V --> S[새 snapshot으로 Policy 재평가]
    S -->|상태 변경으로 불허| D
    S -->|ALLOW| Q
    Q --> E[실행 후 verification]
```

기본 Risk 정책은 다음과 같다.

| Risk | 기본 처리 |
|---|---|
| `READ_ONLY` | precondition 만족 시 확인 없이 실행 |
| `LOW_RISK` | 인수·상태가 유효하면 실행하며 deployment에서 확인을 강제할 수 있음 |
| `MOTION` | 기본 확인 필요, 실행 직전에 상태와 정책 재평가 |
| `HAZARDOUS` | 일반 API·GPT·음성 확인으로 승인할 수 없으며 external approval이 없는 현재 MVP에서는 실행 불가 |

## Stop과 Emergency Stop

```mermaid
flowchart LR
    P[텍스트·전사·로컬 UI/입력] --> M{제한된 전체 발화 패턴}
    M -->|멈춰 / stop| STOP[Safety Supervisor.stop_all]
    M -->|비상 정지 / emergency stop| ESTOP[Safety Supervisor.emergency_stop]
    HW[물리 E-Stop adapter 입력] --> ESTOP
    STOP --> CANCEL[active action 우선 취소]
    ESTOP --> ABORT[active action ABORTING]
    ESTOP --> LATCH[Adapter E-Stop latch]
    CANCEL --> A[감사 이벤트]
    ABORT --> A
    LATCH --> A
    GPT[AI Provider] -. 기다리지 않음 .-> M
    QUEUE[일반 device lock/queue] -. 기다리지 않음 .-> STOP
    QUEUE -. 기다리지 않음 .-> ESTOP
```

| 구분 | `stop_all` | `emergency_stop` |
|---|---|---|
| 목적 | 현재 동작 즉시 중지 | 모든 작업 중지 후 E-Stop latch |
| latch | 일반적으로 하지 않음 | 함 |
| 진입 | `멈춰`, `정지`, Stop API/CLI | `비상 정지`, E-Stop API/CLI/물리 경로 |
| GPT 호출 | 없음 | 없음 |
| 해제 | 해당 없음 | API·GPT·웹 UI에서 불가 |

`정지 기능이 뭐야?`, `멈추지 말고 계속해`, `정지 버튼 상태 알려줘` 같은 문장은 fast path로 오인하지 않도록 제한된 명령 패턴으로 처리한다. 시뮬레이터 latch 해제는 development 환경에서만 `eah safety reset-estop sim-01 --simulator-only`로 가능하다. 실제 adapter의 reset은 물리 reset 상태 확인이 필요하며 이 저장소는 원격 reset API를 제공하지 않는다.

## Adapter 구조

```mermaid
flowchart TB
    SUP[Execution Supervisor<br/>device별 직렬화·timeout·cancel·verify] --> IF[DeviceAdapter Protocol]
    SAFE[Safety Supervisor<br/>독립 high-priority 경로] --> IF
    IF --> SIM[SimulatorAdapter<br/>기본 활성]
    IF --> PROC[ProcessAdapter<br/>trusted task registry]
    IF --> SERIAL[SerialAdapter<br/>JSONL + CRC32 + priority queue]
    IF --> ROS[ROS2Adapter<br/>lazy rclpy + async bridge]
    PROC --> TASK[tasks/run_diagnostics.py]
    SERIAL --> MCU[MCU / ESP32 local controller]
    ROS --> CTRL[ROS 2 services/actions/topics]
    MCU --> PHYS[물리 안전 계층]
    CTRL --> PHYS
```

기본 application composition은 `sim-01`과 `system.run_diagnostics` process task를 연결한다. Serial과 ROS 2 구현 및 fake transport 테스트는 포함되지만 예제 장치는 기본적으로 disabled이며, 실제 배포에서는 장치별 transport 구성과 현장 안전 검증을 거친 composition이 필요하다.

## Action 상태 머신

```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> TRANSCRIBING: voice
    RECEIVED --> PLANNING: text
    TRANSCRIBING --> PLANNING
    PLANNING --> VALIDATING
    VALIDATING --> AWAITING_CONFIRMATION: confirmation required
    VALIDATING --> QUEUED: allowed
    AWAITING_CONFIRMATION --> VALIDATING: fresh revalidation
    AWAITING_CONFIRMATION --> QUEUED: valid token + policy
    QUEUED --> EXECUTING
    EXECUTING --> VERIFYING: verification required
    EXECUTING --> SUCCEEDED: no verification
    VERIFYING --> SUCCEEDED
    RECEIVED --> REJECTED
    PLANNING --> REJECTED
    VALIDATING --> REJECTED
    RECEIVED --> CANCELLING
    TRANSCRIBING --> CANCELLING
    PLANNING --> CANCELLING
    VALIDATING --> CANCELLING
    AWAITING_CONFIRMATION --> CANCELLING
    QUEUED --> CANCELLING
    EXECUTING --> CANCELLING
    VERIFYING --> CANCELLING
    CANCELLING --> CANCELLED
    RECEIVED --> ABORTING: emergency stop
    TRANSCRIBING --> ABORTING: emergency stop
    PLANNING --> ABORTING: emergency stop
    VALIDATING --> ABORTING: emergency stop
    AWAITING_CONFIRMATION --> ABORTING: emergency stop
    QUEUED --> ABORTING: emergency stop
    EXECUTING --> ABORTING: emergency stop
    VERIFYING --> ABORTING: emergency stop
    CANCELLING --> ABORTING: emergency stop
    ABORTING --> ABORTED
    RECEIVED --> FAILED
    TRANSCRIBING --> FAILED
    PLANNING --> FAILED
    VALIDATING --> FAILED
    QUEUED --> FAILED
    EXECUTING --> FAILED
    VERIFYING --> FAILED
```

terminal 상태에서 재실행할 수 없다. verification이 필요한 Action은 `EXECUTING → SUCCEEDED`로 직접 전환할 수 없고, confirmation Action은 유효한 token과 즉시 재평가 없이는 queue/execution으로 갈 수 없다.

## 빠른 시작: Mock AI + simulator

요구 사항은 Python 3.12 이상과 [uv](https://docs.astral.sh/uv/)다. OpenAI API key나 하드웨어는 필요하지 않다.

```bash
cd /home/k4nul/git/embodied-agent-harness
uv sync --all-extras
uv run alembic upgrade head
uv run eah doctor
uv run eah demo
uv run eah serve
```

브라우저에서 `http://127.0.0.1:8000/`을 열면 정적 UI가 표시된다. API 문서는 `http://127.0.0.1:8000/docs`다. 기본 bind는 loopback이고 CORS는 활성화하지 않는다.

CLI 예:

```bash
uv run eah command text "상태 알려줘" --device sim-01
uv run eah command text "LED 켜줘" --device sim-01
uv run eah command text "서보를 45도로 움직여" --device sim-01
uv run eah command voice ./sample.wav --device sim-01
uv run eah devices state sim-01
uv run eah capabilities validate
```

`eah demo`는 상태·LED·거리 조회, servo confirmation과 progress/verification, allowlisted 진단, Stop fast path, E-Stop latch, latch 이후 motion 거부, audit chain 검증을 순서대로 실행한다. 어느 단계든 실패하면 0이 아닌 exit code를 반환한다.

## OpenAI Provider

기본값은 `EAH_AI_PROVIDER=mock`이다. 실제 OpenAI 연동은 서버 측에서 공식 Python SDK의 Responses API function calling을 사용하며 Assistants API를 사용하지 않는다. function schema는 `strict: true`, `additionalProperties: false`이고, `parallel_tool_calls: false`, `store: false`를 적용한다. 반환된 tool name과 JSON arguments는 로컬 Registry에서 다시 검증하며 여러 tool call이나 복합 state-changing 명령은 거부한다. 실행 결과 요약 호출에는 도구를 전달하지 않으므로 추가 동작이 생기지 않는다.

```bash
export EAH_AI_PROVIDER=openai
export OPENAI_API_KEY='your-server-side-key'
export OPENAI_MODEL='gpt-5.6'
export OPENAI_TRANSCRIBE_MODEL='gpt-4o-transcribe'
export EAH_OPENAI_STORE=false
uv run eah serve
```

모델명은 환경 변수로 교체할 수 있다. API key는 브라우저·response·audit에 넣지 말고 서버 secret으로만 주입한다. `OPENAI_API_KEY`가 없으면 OpenAI mode startup은 실패하지만 Mock AI, 로컬 Stop과 E-Stop의 설계는 외부 모델 응답에 의존하지 않는다. 구현 기준은 공식 [Function calling](https://developers.openai.com/api/docs/guides/function-calling), [Structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs), [File transcription](https://developers.openai.com/api/docs/guides/speech-to-text) 문서다.

## Push-to-talk 음성 입력

웹 UI에서 녹음 시작/중지 버튼으로 최대 15초를 녹음한다. 브라우저는 측정한 녹음 길이와 audio blob을 서버의 `/api/v1/commands/voice`로 multipart 업로드하고, 서버는 선언된 길이·MIME·byte 크기를 검사한다. 서버는 전사 후 `voice.transcribed` SSE를 먼저 발행하고 동일한 text command pipeline을 호출하며, UI는 SSE가 도착할 때 transcript를 갱신하고 command 응답으로도 보완한다. 이벤트 발행 순서는 실행보다 앞서지만 브라우저 전달·렌더링 완료를 서버가 확인하지는 않는다. 따라서 motion은 confirmation 전에 transcript를 확인할 수 있지만, 확인이 필요 없는 조회·저위험 action은 transcript가 화면에 표시되기 전에 완료될 수 있다. 항상 듣는 마이크는 기본값이 아니다. raw audio는 DB·감사 로그·영구 파일로 저장하지 않으며 request-lifetime upload spool은 endpoint 종료 시 닫는다. 허용 MIME은 `audio/webm`, `audio/wav`, `audio/mpeg`, `audio/mp4`, `audio/ogg`이고 크기 제한은 기본 10 MiB다. 현재 multipart endpoint는 client가 보낸 duration을 검사하지만 encoded media duration을 독립적으로 분석하지는 않는다.

Mock transcription은 테스트와 오프라인 동작을 위한 dependency-injected transcript를 사용한다. OpenAI mode에서는 API key가 서버에만 있고, STT 실패는 action 성공으로 가장하지 않는다. 브라우저의 선택적 `speechSynthesis`는 결과 읽기 전용이며 물리 실행 상태를 바꾸지 않는다. 자세한 내용은 [voice pipeline](docs/voice-pipeline.md)을 참고한다.

## HTTP confirmation 예제

```bash
curl --fail-with-body \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: servo-demo-1' \
  --data '{"device_id":"sim-01","text":"서보를 45도로 움직여","locale":"ko-KR"}' \
  http://127.0.0.1:8000/api/v1/commands/text
```

응답의 `action_id`와 `confirmation.token`을 body로 제출한다. token은 URL, log 또는 브라우저 console에 남기지 않는다.

```bash
curl --fail-with-body \
  -H 'Content-Type: application/json' \
  --data '{"token":"ONE_TIME_TOKEN"}' \
  http://127.0.0.1:8000/api/v1/actions/ACTION_ID/confirm
```

token은 action ID, device ID, capability ID, arguments digest, policy version에 묶이며 기본 60초 뒤 만료된다. 원문은 발급 응답에서 한 번만 반환되고 DB에는 hash만 저장한다. 더 많은 예시는 [examples/curl-examples.sh](examples/curl-examples.sh)에 있다.

## Simulator

```bash
uv run eah simulator state sim-01
uv run eah simulator set-distance sim-01 0.15
uv run eah simulator set-obstacle sim-01 true
uv run eah simulator inject-failure sim-01 verification
uv run eah safety stop sim-01
uv run eah safety emergency-stop sim-01
uv run eah safety reset-estop sim-01 --simulator-only
```

fault injection과 reset은 development 전용이다. production/test simulator는 이를 거부한다. 자세한 상태와 fault 시나리오는 [simulator/README.md](simulator/README.md)에 있다.

Simulator CLI의 state mutation, one-shot fault, Stop generation과 E-Stop latch는 SQLite 파일 옆의 권한 `0600` 로컬 상태 파일에 원자적으로 기록된다. 따라서 다음 CLI 실행과 이미 떠 있는 server의 다음 snapshot에도 반영되며, 실행 중 servo는 외부 Stop/E-Stop generation 변경을 감지해 중단한다. `eah demo`만 반복 가능한 smoke test를 위해 이 persistent simulator state에서 의도적으로 격리된다.

## 신뢰된 process task

`system.run_diagnostics`는 [config/process-tasks.yaml](config/process-tasks.yaml)에 로컬 운영자가 등록한 task만 실행한다. 현재 task는 `tasks/run_diagnostics.py`를 호출해 Python, DB, Registry, simulator와 adapter health, UTC time을 JSON으로 반환한다. 실행 파일·고정 인수·working directory·허용 환경·timeout·출력 제한은 모델이나 요청에서 받지 않는다.

새 process task를 추가할 때는 Capability와 matching `taskId` binding을 먼저 등록하고, task registry의 executable과 trusted file arguments가 allowlist root 내부 regular file인지 검토한다. adapter는 `asyncio.create_subprocess_exec`, 새 process session, 제한된 환경, stdout/stderr cap, timeout 시 process group SIGTERM 후 SIGKILL을 사용한다. 자세한 절차는 [capability authoring](docs/capability-authoring.md)과 [adapters](docs/adapters.md)에 있다.

## Serial과 ESP32

`devices/serial-example.yaml`은 기본 disabled다. 실제 port와 권한을 현장 설정에 맞게 바꾸고, 안전 검증 후 composition에서 adapter를 활성화해야 한다. Serial Adapter는 version/sequence/request ID/CRC32가 포함된 canonical JSONL, correlation, max frame, heartbeat, bounded reconnect, idempotent-only retry와 priority stop queue를 구현한다. reference PlatformIO firmware는 `firmware/esp32-reference`에 있으며 `SIMULATION_MODE`로 센서 없이 빌드할 수 있다.

```bash
cd firmware/esp32-reference
platformio run
```

PlatformIO와 실제 장치 검증은 선택 사항이며 실행하지 않았다면 성공으로 간주하면 안 된다. 프로토콜은 [serial protocol](docs/serial-protocol.md), 하드웨어 제한은 [hardware safety](docs/hardware-safety.md)를 참고한다.

## ROS 2

ROS import는 adapter 활성화 시점까지 지연되므로 `rclpy`가 없는 기본 Python 환경에서도 core package와 fake transport 테스트가 동작한다. `devices/ros2-example.yaml`은 의미가 명확한 `eah_demo_interfaces` service/action/topic mapping 예제지만, 해당 ROS interface package는 이 저장소에서 빌드·설치하지 않는다. 실제 환경에서는 동일한 의미의 custom interface를 설치하고 adapter composition을 연결해야 한다.

현재 기본 CI는 fake service/action feedback/cancel/stop/shutdown 경로만 검증한다. 실제 ROS graph 연결을 검증했다고 주장하지 않는다. 자세한 내용은 [ROS 2 integration](docs/ros2-integration.md)을 참고한다.

## 테스트와 품질 검증

```bash
make verify

# 또는 개별 실행
uv run ruff format --check .
uv run ruff check .
uv run mypy --strict src/eah
uv run pytest --cov=src/eah --cov-report=term-missing --cov-fail-under=85
uv run eah capabilities validate
uv run eah doctor
uv run eah demo
uv run eah audit verify
```

테스트는 실제 OpenAI API, ROS 2 runtime 또는 하드웨어에 의존하지 않는다. OpenAI SDK call은 fake client로, Serial/ROS는 fake transport로 검증한다. 실제 환경 통합 결과는 각 환경에서 별도로 기록해야 한다.

## Docker simulator mode

```bash
docker compose up --build
```

Compose는 non-root user, read-only root filesystem, capability drop와 persistent SQLite volume을 사용한다. Linux host networking에서 gateway가 host의 `127.0.0.1:8000`에만 bind하므로 browser UI를 `http://127.0.0.1:8000/`에서 사용할 수 있다.

```bash
curl --fail http://127.0.0.1:8000/health
```

`network_mode: host`는 Linux 동작을 전제로 하며 Docker Desktop의 host networking 지원 여부는 환경별로 확인해야 한다. OpenAI key는 image에 포함하지 않는다. serial device mount는 기본 비활성이고 ROS 2는 별도 host/image 구성이 필요하다. 외부 interface로 bind하는 별도 배포에서는 `EAH_API_TOKEN`, TLS reverse proxy, 인증 header 전달, rate limiting과 네트워크 접근 제어를 함께 구성한다. 자세한 절차는 [operations](docs/operations.md)에 있다.

## 설정 우선순위와 보안 기본값

설정 우선순위는 CLI override → 환경 변수 → deployment YAML → 코드 기본값이다. `EAH_CONFIG`로 YAML 경로를 지정할 수 있다. `.env.example`에는 secret 예시 값만 있고 실제 key는 없다.

- 기본 bind `127.0.0.1`, CORS 비활성화
- non-loopback bind는 `EAH_API_TOKEN` 없이는 startup 거부
- non-loopback의 UI·OpenAPI를 포함한 모든 HTTP 경로에 Bearer 인증 적용
- request/audio 크기와 MIME 검사
- raw audio, Authorization, OpenAI key, confirmation token 원문 비기록
- SQLite WAL, foreign keys, busy timeout, UTC timestamp
- `health`는 process liveness, `ready`는 DB·Alembic revision/head 일치·Registry·필수 adapter 상태
- audit chain은 tamper-evident일 뿐 전자서명이나 법적 부인 방지 수단이 아님

## 문서

- [Architecture](docs/architecture.md)
- [Threat model](docs/threat-model.md)
- [Capability authoring](docs/capability-authoring.md)
- [Policy Engine](docs/policy-engine.md)
- [Adapters](docs/adapters.md)
- [Voice pipeline](docs/voice-pipeline.md)
- [Serial protocol](docs/serial-protocol.md)
- [ROS 2 integration](docs/ros2-integration.md)
- [Hardware safety](docs/hardware-safety.md)
- [Operations](docs/operations.md)
