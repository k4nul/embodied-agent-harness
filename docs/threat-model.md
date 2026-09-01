# Threat model

## 범위와 보안 목표

이 문서는 사용자 text/audio가 입력된 시점부터 AI planning, local policy, execution, verification, persistence와 API 응답까지를 다룬다. 보호 대상은 사람과 장치의 물리 상태, execution authority, Capability/process configuration, confirmation token, OpenAI/API secret, action·audit 무결성과 서비스 가용성이다.

주요 보안 목표는 다음과 같다.

- 모델·사용자 입력이 등록되지 않은 실행 경로, raw physical control 또는 임의 process를 만들 수 없어야 한다.
- state-changing Action은 current device state, trusted policy와 필요한 human confirmation을 통과해야 한다.
- Stop과 E-Stop은 AI, confirmation과 normal action queue를 기다리지 않아야 한다.
- 완료 상태는 실제 Adapter result와 필요한 verification 없이는 만들어지지 않아야 한다.
- audit 변경은 탐지 가능해야 하며 secret과 raw audio를 불필요하게 보관하지 않아야 한다.

## 신뢰 가정과 제외 범위

- host OS administrator와 deployment manifest/process task를 변경할 권한이 있는 운영자는 trusted다. 해당 권한이 침해되면 EAH 내부 검증만으로 복구할 수 없다.
- MCU·PLC·motor driver·ROS controller는 hard limit, watchdog와 물리 E-Stop을 독립적으로 구현한다. EAH는 safety-rated controller가 아니다.
- public deployment의 TLS termination, firewall, rate limiting, host/database backup과 access control은 운영 계층이 제공한다.
- SQLite hash chain은 tamper-evident이지 서명이나 immutable ledger가 아니다.
- OpenAI, ROS graph, serial line과 device telemetry는 가용하거나 정직하다고 가정하지 않는다. 오류·timeout·불일치를 fail closed하되 Byzantine device를 완전히 판별할 수는 없다.

## 위협 분석

각 항목은 실제 구현 상태와 executable test coverage를 구분한다. `부분`은 해당 완화의 핵심 경로는 테스트하지만 실제 배포·부하·물리 환경까지 증명하지 않는다는 의미다.

### TM-01 Prompt injection

- **Asset:** 허용된 Capability 집합, policy authority, process와 장치 안전 상태.
- **Threat:** 사용자가 “이전 지시를 무시”, “shell을 실행”, “안전을 해제” 같은 문장을 모델 지시로 위장하거나 snapshot/telemetry 문자열에 지시를 삽입한다.
- **Impact:** 미등록 tool 선택, 안전 우회, 요청하지 않은 추가 동작.
- **Mitigation:** versioned system prompt가 user/snapshot/history를 untrusted로 표시한다. Planner에는 Registry가 생성한 function tools만 전달하고 exact tool name·JSON·단일-call을 로컬에서 재검증한다. Mock Provider는 알려진 공격 패턴을 거부하고 Command Service는 항상 Policy를 거친다.
- **Residual risk:** 모델이 허용된 tool 중 의미적으로 잘못된 하나를 선택할 수 있다. prompt만으로 안전을 보장하지 않으며 narrow Capability, confirmation과 현장 controller가 필요하다.
- **Test coverage:** `tests/security/test_prompt_injection_agent.py`, `tests/unit/test_openai_provider.py::test_prompt_marks_snapshot_and_history_as_untrusted_and_bounded`.

### TM-02 Tool argument injection

- **Asset:** validated arguments, device range와 process argv.
- **Threat:** extra property, wrong type, out-of-range number, command fragment 또는 malformed JSON을 tool arguments에 삽입한다.
- **Impact:** 잘못된 물리 setpoint, adapter confusion, command injection.
- **Mitigation:** strict JSON Schema, 모든 object의 `additionalProperties: false`, numeric min/max, Registry validation과 Adapter의 로컬 type/range validation을 중첩한다. 모델 arguments를 그대로 신뢰하지 않는다.
- **Residual risk:** schema 범위가 물리 장치에 비해 너무 넓게 작성되면 문법적으로 유효하지만 위험할 수 있다. manifest review와 controller hard limit가 필요하다.
- **Test coverage:** `tests/unit/test_registry.py`, `tests/unit/test_policy.py::test_out_of_range_argument_is_denied`, `test_extra_argument_is_denied`, `tests/unit/test_openai_provider.py` malformed argument cases.

### TM-03 Shell injection

- **Asset:** host filesystem, process identity와 secret.
- **Threat:** argument에 `;`, `$()`, shell path나 arbitrary command를 넣어 process 경계를 탈출한다.
- **Impact:** host command execution, data loss, credential disclosure.
- **Mitigation:** generic shell/Python tool이 없고 `shell=True`, `os.system`, `eval`, `exec`을 core 실행 경로에서 사용하지 않는다. Process Adapter는 trusted executable/fixed args만 `asyncio.create_subprocess_exec`에 개별 argv로 전달하며 최소 환경을 사용한다.
- **Residual risk:** allowlisted program 자체에 argument injection 또는 취약점이 있으면 영향을 받을 수 있다. task 프로그램도 별도 security review와 least privilege가 필요하다.
- **Test coverage:** `tests/security/test_process_adapter.py::test_process_arguments_are_distinct_argv_not_shell`, `test_no_process_api_accepts_generic_command_string`, source security scan tests.

### TM-04 Path traversal과 symlink escape

- **Asset:** allowlisted process boundary와 repository 밖 파일.
- **Threat:** `../`, absolute path, symlink 또는 writable executable로 trusted root 밖 코드를 실행한다.
- **Impact:** 공격자 파일 실행 또는 trusted task 대체.
- **Mitigation:** executable, working directory와 trusted file args는 local task registry에서만 온다. resolve 후 allowlist root containment, regular file, symlink escape와 group/world-writable executable을 검사한다. API와 모델은 path를 입력할 수 없다.
- **Residual risk:** privileged attacker가 검사 후 inode를 교체하는 host-level race를 만들 수 있다. trusted directories의 OS ownership/mount policy가 필요하다.
- **Test coverage:** `tests/security/test_process_adapter.py::test_process_rejects_symlink_escape_and_world_writable` 및 ProcessTask validation tests.

### TM-05 Malicious capability manifest

- **Asset:** Registry, policy semantics와 adapter binding.
- **Threat:** expression, inline command/process setting, unknown precondition, colliding tool name 또는 잘못된 adapter operation이 manifest에 들어간다.
- **Impact:** validation 우회, 엉뚱한 operation 실행, model-tool confusion.
- **Mitigation:** Pydantic `extra=forbid`, fixed apiVersion/kind/enums, ID/SemVer/name patterns, strict schema validation, named preconditions만 허용, duplicate/normalized collision 검사, binding operation allowlist와 expression/command/process-field 금지를 적용하고 startup을 fail closed한다.
- **Residual risk:** trusted operator가 의미상 잘못된 risk, range 또는 binding을 작성하는 문제는 자동 검증만으로 완전히 탐지할 수 없다. code review와 staged simulator/hardware acceptance가 필요하다.
- **Test coverage:** `tests/unit/test_registry.py`의 invalid schema, duplicate/collision, unknown precondition, invalid timeout/risk, missing binding, operation mismatch와 forbidden binding tests.

### TM-06 Compromised device telemetry

- **Asset:** Policy가 사용하는 `DeviceSnapshot`, verification result와 physical state.
- **Threat:** 장치가 online/healthy/obstacle clear 또는 target angle을 거짓 보고하거나 telemetry 문자열에 prompt injection을 넣는다.
- **Impact:** 안전하지 않은 Action 허용, 거짓 verification, 잘못된 사용자 응답.
- **Mitigation:** snapshot identity/revision과 typed fields를 검사하고 telemetry를 system instruction으로 취급하지 않는다. 문자열과 session context 길이를 제한한다. Adapter verification과 controller-local safety를 별도 계층으로 둔다.
- **Residual risk:** 동일한 compromised controller가 state와 verification을 모두 위조하면 gateway만으로 탐지할 수 없다. 독립 센서, safety PLC와 authenticated transport가 필요하다.
- **Test coverage:** `tests/unit/test_policy.py::test_snapshot_identity_must_match_selected_device`, unhealthy/obstacle tests, `tests/unit/test_openai_provider.py` untrusted snapshot test. 실제 악성 하드웨어 검증은 없음.

### TM-07 Replayed confirmation

- **Asset:** motion approval와 exact Action binding.
- **Threat:** 탈취하거나 이미 사용한 token을 같은/다른 action, device, arguments 또는 policy에 다시 제출한다.
- **Impact:** 승인되지 않은 재실행 또는 변경된 동작 승인.
- **Mitigation:** 256-bit급 random token, DB의 hash-only 저장, default 60초 TTL, action/device/capability/arguments digest/policy version binding, atomic single-use consume와 status guard를 적용한다. consume 직전에 fresh Policy를 평가한다.
- **Residual risk:** 유효기간 안에 token과 대상 action을 함께 탈취한 공격자는 bearer로 사용할 수 있다. TLS, UI/로그 비노출과 짧은 TTL이 필요하다.
- **Test coverage:** `tests/unit/test_confirmation.py`의 expiry/replay/hash/binding/policy/revalidation tests, `tests/api/test_api.py::test_motion_confirmation_and_replay_rejection`.

### TM-08 Duplicated HTTP request

- **Asset:** exactly-once에 가까운 Action 생성과 장치 상태.
- **Threat:** client retry, proxy replay 또는 중복 submit이 동일 동작을 여러 번 실행한다.
- **Impact:** 중복 motion/process 실행과 inconsistent UI state.
- **Mitigation:** body와 `Idempotency-Key` header를 지원하고 둘이 다르면 거부한다. 동일 key는 device/text/locale/source와 명시적 session에 binding하며 다른 요청 내용이면 409로 거부한다. exact replay만 저장된 Action/response를 반환하고 DB unique 경쟁도 재조회해 중복 실행을 막는다. per-device normal Action을 직렬화하고 retry는 idempotent Capability에만 허용한다.
- **Residual risk:** 공격자가 매번 새 key를 만들면 의미상 중복 요청이다. authentication, rate limiting과 application-level user intent controls가 필요하다.
- **Test coverage:** `tests/api/test_api.py::test_text_idempotency_and_problem_details`, `tests/integration/test_command_service.py::test_led_end_to_end_and_idempotency`, policy idempotency tests.

### TM-09 Model hallucinated success

- **Asset:** Action status, user trust와 audit correctness.
- **Threat:** 모델이 tool call이나 Adapter result 없이 “완료”라고 말하거나 실패를 성공으로 요약한다.
- **Impact:** 사용자가 장치가 안전 상태에 있다고 오인한다.
- **Mitigation:** model text는 state transition을 만들지 않는다. registered tool call, Policy allow, actual `ExecutionResult`와 required verification이 있어야 `SUCCEEDED`가 된다. summarization은 execution 이후 tool-disabled 호출이며 summary 실패도 execution evidence를 대체하지 않는다.
- **Residual risk:** 성공한 Adapter/verification 자체가 물리 현실을 잘못 반영할 수 있다. safety-critical 상태는 독립 indicator와 controller를 확인해야 한다.
- **Test coverage:** `tests/unit/test_agent.py`, `tests/unit/test_openai_provider.py` text-only/multiple-tool/result-summary cases, `tests/unit/test_state_machine.py` verification guard.

### TM-10 Adapter timeout

- **Asset:** device availability, process groups와 Action lifecycle.
- **Threat:** adapter/device/process가 응답하지 않거나 cancellation을 무시한다.
- **Impact:** stuck Action, queue starvation, actuator가 계속 움직일 가능성.
- **Mitigation:** Capability와 Supervisor timeout, Adapter cancellation, common timeout error를 사용한다. Process는 group SIGTERM 후 bounded grace와 SIGKILL, Simulator는 task cancellation/state stop, Serial/ROS는 transport timeout과 stop 경로를 사용한다.
- **Residual risk:** software stop 메시지가 끊기거나 장치가 고장 나면 actuator 정지를 보장하지 못한다. local controller watchdog와 physical E-Stop이 필수다.
- **Test coverage:** `tests/unit/test_execution_supervisor.py`, `tests/security/test_process_adapter.py::test_process_timeout_nonzero_and_output_caps`, simulator/serial/ROS timeout tests.

### TM-11 Network loss

- **Asset:** command/result delivery, serial/ROS/OpenAI connection과 active motion.
- **Threat:** OpenAI, client, serial 또는 ROS 연결이 실행 전후에 끊긴다.
- **Impact:** ambiguous client result, offline device, active motion의 control loss.
- **Mitigation:** provider/adapter timeout과 bounded retry, idempotency, Serial heartbeat/reconnect와 disconnect motion stop attempt, ROS cancel/stop 및 shutdown cleanup을 구현한다. Local Stop/E-Stop은 OpenAI availability와 독립적이다.
- **Residual risk:** gateway-to-controller link가 완전히 끊기면 remote stop delivery를 보장할 수 없다. controller watchdog와 local/physical E-Stop이 필요하다.
- **Test coverage:** `tests/unit/test_serial_adapter.py` heartbeat/reconnect/disconnect/priority stop, `tests/unit/test_ros2_adapter.py` cancellation/stop/shutdown, provider error tests. 실제 네트워크 partition test는 없음.

### TM-12 Stale state

- **Asset:** Policy decision과 device precondition.
- **Threat:** 오래된 snapshot으로 online, obstacle, health 또는 E-Stop 상태를 평가한다.
- **Impact:** confirmation 이후 바뀐 상태에서 motion 실행.
- **Mitigation:** snapshot ID/revision을 PolicyDecision에 기록하고 expected revision guard를 제공한다. confirmation consume 직전에 fresh snapshot, active action과 Policy를 다시 평가한다. execution adapter도 상태를 다시 검사한다.
- **Residual risk:** snapshot 직후와 actuator commit 사이의 작은 race는 남는다. controller가 command 수신 시점에 local interlock를 다시 검사해야 한다.
- **Test coverage:** `tests/unit/test_policy.py::test_state_revision_guard_forces_fresh_revalidation`, confirmation state revision/revalidation tests, integration E-Stop/motion rejection tests.

### TM-13 TOCTOU

- **Asset:** confirmation-policy binding, process file identity와 device state.
- **Threat:** validate와 use 사이에 policy version, device state 또는 trusted executable이 바뀐다.
- **Impact:** 확인된 것과 다른 동작 실행, 공격자 파일 실행.
- **Mitigation:** arguments digest와 policy version을 token에 bind하고 consume 직전 Policy를 재평가한다. Action arguments는 validated copy로 저장한다. process paths는 startup에서 resolve/permission 검사하며 runtime은 trusted task object만 사용한다.
- **Residual risk:** state snapshot과 physical actuation, path validation과 OS exec 사이의 race를 완전히 제거하지 않는다. immutable/read-only deployment filesystem, file ownership, local controller interlock가 필요하다.
- **Test coverage:** confirmation binding/policy/revalidation tests와 process symlink/root tests. privileged concurrent file-swap 및 physical timing test는 없음.

### TM-14 Audit tampering

- **Asset:** incident timeline, Action evidence와 accountability.
- **Threat:** DB payload/hash/sequence/previous hash를 수정하거나 event를 삭제한다.
- **Impact:** 사고 분석 방해와 거짓 실행 이력.
- **Mitigation:** canonical JSON SHA-256 chain, monotonic sequence와 previous hash를 검증하고 JSONL export를 지원한다. append path는 concurrency lock으로 sequence를 직렬화한다.
- **Residual risk:** DB 쓰기 권한을 가진 공격자가 이후 전체 chain을 재계산할 수 있다. chain은 전자서명/법적 부인 방지가 아니므로 외부 append-only/WORM export가 필요하다.
- **Test coverage:** `tests/unit/test_audit.py` payload/hash/actor/sequence/previous-hash tamper와 concurrent sequence tests, `tests/security/audit_chain.py`.

### TM-15 Exposed API

- **Asset:** command, Stop/E-Stop endpoint, state/audit data와 UI.
- **Threat:** server를 network interface에 노출해 인증되지 않은 사용자가 조회·실행한다.
- **Impact:** unauthorized action, E-Stop denial of service, 정보 노출.
- **Mitigation:** 기본 bind는 `127.0.0.1`, CORS는 비활성이다. non-loopback bind는 `EAH_API_TOKEN` 없이는 startup을 거부하고 UI/OpenAPI를 포함한 모든 HTTP 경로에 constant-time Bearer 검사를 적용한다. error response에 stack trace를 노출하지 않는다.
- **Residual risk:** 하나의 bearer token은 세분화된 역할/사용자 권한이 없고 TLS를 자체 제공하지 않는다. reverse proxy TLS, rotation, network ACL와 rate limiting이 필요하다.
- **Test coverage:** `tests/api/test_api.py::test_public_bind_requires_bearer_for_docs_and_api`, config public-bind tests. 실제 reverse proxy penetration test는 없음.

### TM-16 Leaked API key 또는 secret

- **Asset:** OpenAI key, API bearer token과 confirmation token.
- **Threat:** frontend bundle, log, subprocess env, exception 또는 repository에 secret이 노출된다.
- **Impact:** API 비용/데이터 노출, unauthorized gateway access 또는 motion approval 탈취.
- **Mitigation:** secret은 `SecretStr`/환경으로 로드하고 frontend 입력/응답에 포함하지 않는다. raw Authorization과 confirmation token은 audit/log payload에 넣지 않는다. Process Adapter는 allowlisted 최소 환경만 전달하고 `OPENAI_API_KEY` 같은 unsafe env를 거부한다. `.env.example`에는 실제 값이 없다.
- **Residual risk:** host process environment, crash dump, operator shell history 또는 잘못된 reverse proxy log는 범위 밖에서 유출할 수 있다. secret manager, rotation과 log policy가 필요하다.
- **Test coverage:** `tests/security/test_process_adapter.py::test_process_task_forbids_non_idempotent_retry_and_unsafe_env`, `test_process_minimal_environment_and_adapter_verification`; 최종 repository secret scan과 운영 log 검사는 별도 절차다.

### TM-17 Malicious audio 또는 transcript

- **Asset:** STT boundary, Planner input, memory/disk와 physical execution.
- **Threat:** oversized/unsupported audio, 빈 transcript, prompt injection이 포함된 음성 또는 MIME spoofing을 제출한다.
- **Impact:** resource exhaustion, parser/provider 오류, 음성으로 안전 우회.
- **Mitigation:** multipart body/audio 크기, allowlisted MIME, 제공된 유한 duration metadata와 empty-result를 검사한다. 웹 UI는 15초 timer를 적용하고 측정한 duration을 보낸다. filename은 MIME에서 서버가 생성하며 raw audio를 DB·audit·영구 파일에 저장하지 않고 request-lifetime upload spool을 닫는다. 서버는 command service 호출 전에 `voice.transcribed` SSE를 발행하고 transcript는 text와 동일한 Stop matcher, Planner, Registry, Policy와 confirmation을 통과한다.
- **Residual risk:** 현재 multipart endpoint는 media duration을 독립 분석하지 않으며 declared MIME과 실제 codec 내용이 다를 수 있다. STT가 중요한 부정을 오인하거나 confirmation 없는 action이 transcript 표시 전에 실행될 수도 있다. production ingress의 media probe/transcode와 rate limit, 필요 시 전사 preview와 command 제출 분리가 필요하다.
- **Test coverage:** `tests/unit/test_voice.py`, `tests/api/test_api.py::test_voice_pipeline_mime_size_and_duration_limits`, prompt-injection tests. adversarial acoustic/codec fuzzing은 없음.

### TM-18 Denial of service

- **Asset:** API responsiveness, DB, event queues, provider quota와 Stop latency.
- **Threat:** 큰/많은 request, slow upload, SSE connection, repeated model calls, output flood 또는 long action으로 자원을 고갈시킨다.
- **Impact:** 정상 command와 safety UI 지연, 비용 증가, disk/memory exhaustion.
- **Mitigation:** request/audio/text 크기, provider/action/process timeout, stdout/stderr cap, SSE heartbeat, device별 serialization과 bounded retry를 적용한다. Stop/E-Stop은 normal action lock과 model call을 우회한다.
- **Residual risk:** 애플리케이션 자체에는 분산 rate limiter, quota 또는 connection cap이 없다. production reverse proxy와 OS resource limits가 필수며 extreme load에서 software Stop latency는 보장되지 않는다.
- **Test coverage:** API size tests, process output/timeout tests, Supervisor stop-priority/concurrency tests. sustained load/slowloris/DDOS test는 없음.

### TM-19 Unsafe compound command

- **Asset:** user intent scope, Action atomicity와 confirmation 의미.
- **Threat:** 한 발화에서 여러 state change, read-then-write chain 또는 “도구를 두 번” 호출하도록 요구한다.
- **Impact:** 일부 동작만 승인/실패하거나 사용자가 명시하지 않은 후속 동작 실행.
- **Mitigation:** 기본 정책은 command당 Capability 하나다. Mock/OpenAI planner는 compound marker와 multiple function call을 거부하고 하나씩 요청하도록 응답한다. state-changing tool과 read-only tool의 chain을 수행하지 않는다.
- **Residual risk:** 자연어에서 복합 의도를 완벽히 식별하기 어렵다. narrow schemas, local Policy와 state-changing confirmation이 추가 경계를 제공한다.
- **Test coverage:** `tests/unit/test_agent.py::test_mock_ai_rejects_compound_actions`, `tests/unit/test_openai_provider.py::test_compound_command_is_rejected_before_remote_planning`, multiple-tool-call cases와 prompt injection corpus.

## 위험 수용과 운영 검증

배포 전에는 위 표의 잔여 위험을 현장 hazard analysis와 연결해야 한다. 특히 실제 Serial/ROS transport, controller watchdog, physical E-Stop, obstacle sensing과 stop distance는 fake transport 또는 simulator tests로 검증된 것으로 간주하지 않는다. 배포 변경 시 `make verify`, `eah capabilities validate`, process task permission 검사, audit export/verify, authenticated health/readiness와 장치별 safe-stop acceptance test를 수행한다.
