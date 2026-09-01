# Operations

## 운영 범위

기본 배포는 loopback-bound FastAPI gateway, SQLite, Mock/OpenAI Provider, `sim-01`과 allowlisted diagnostics process로 구성된다. Serial/ROS 실제 장치는 배포 composition과 현장 안전 검증이 추가로 필요하다.

EAH는 safety-certified controller가 아니다. gateway process가 정지하거나 네트워크가 끊겨도 장치가 안전 상태로 전환되도록 MCU·PLC·ROS controller·motor driver watchdog, hard limits와 물리 E-Stop을 독립적으로 운영한다.

## 설치와 사전 점검

```bash
cd /home/k4nul/git/embodied-agent-harness
uv sync --frozen --all-extras
uv run alembic upgrade head
uv run eah capabilities validate
uv run eah doctor
```

`eah doctor`는 config load, DB connection, Alembic DB revision과 repository head의 exact 일치, Registry/device binding, data directory, selected AI provider/key presence, simulator, optional Serial/ROS dependency와 process task security를 확인한다. secret 값은 출력하지 않는다. optional dependency의 `INFO`는 simulator-only 배포 실패가 아니다. `/ready`도 revision이 head와 다르면 HTTP 503을 반환한다. 단위 테스트용 `environment=test`만 격리 DB에 `create_all`을 허용하며 이를 운영 migration 증거로 취급하지 않는다.

`eah serve`와 `eah demo`는 시작 전에 repository-controlled Alembic migration을 적용한다. 운영 release gate에서도 다음을 명시적으로 실행해 결과를 배포 로그에 남긴다.

```bash
uv run alembic upgrade head
uv run alembic current
uv run alembic heads
```

일반 application composition은 production/development schema를 암묵적으로 생성하지 않는다. migration을 적용하지 않은 직접 ASGI 실행은 readiness가 닫힌 상태로 유지된다.

## 설정

설정 우선순위는 CLI argument → environment → deployment YAML → code default다. CLI는 `serve --host/--port`를 override하고, `EAH_CONFIG`는 CLI가 읽을 YAML path를 지정한다.

주요 값:

| 설정 | 기본값 | 운영 의미 |
|---|---|---|
| `EAH_ENVIRONMENT` | `development` | `development`, `test`, `production` |
| `EAH_HOST` / `EAH_PORT` | `127.0.0.1` / `8000` | non-loopback은 API token 필수 |
| `EAH_DATABASE_URL` | `sqlite+aiosqlite:///./data/eah.db` | persistent writable path 사용 |
| `EAH_AI_PROVIDER` | `mock` | `mock` 또는 `openai` |
| `OPENAI_API_KEY` | 없음 | OpenAI mode의 server secret |
| `OPENAI_MODEL` | `gpt-5.6` | deployment에서 교체 가능 |
| `OPENAI_TRANSCRIBE_MODEL` | `gpt-4o-transcribe` | server-side STT model |
| `EAH_OPENAI_STORE` | `false` | 구현이 false만 허용 |
| `EAH_CONFIRMATION_TTL_SECONDS` | `60` | 1~600초 |
| `EAH_AUDIO_MAX_BYTES` | `10485760` | multipart audio 상한 |
| `EAH_SHUTDOWN_TIMEOUT_SECONDS` | `5` | Adapter cleanup 상한 |
| `EAH_API_TOKEN` | 없음 | public bind bearer secret |

Pydantic nested settings는 `__` delimiter를 사용한다. 예: `EAH_POLICY__ALLOW_MOTION_WITHOUT_CONFIRMATION=false`. 실제 secret은 `.env.example`, image, repository 또는 frontend bundle에 기록하지 않는다.

## Local simulator 실행

```bash
export EAH_ENVIRONMENT=production
export EAH_HOST=127.0.0.1
export EAH_AI_PROVIDER=mock
uv run eah serve
```

다른 terminal에서 확인한다.

```bash
curl --fail http://127.0.0.1:8000/health
curl --fail http://127.0.0.1:8000/ready
uv run eah command text "상태 알려줘" --device sim-01
```

`/health`는 process가 HTTP 요청을 받을 수 있는지만 나타낸다. `/ready`는 DB, Registry와 enabled simulator snapshot을 검사한다. OpenAI 장애를 readiness 실패로 만들지 않으므로 local Stop/E-Stop은 provider 장애 중에도 사용할 수 있다.

## OpenAI mode

```bash
export EAH_AI_PROVIDER=openai
export OPENAI_API_KEY='from-a-secret-manager'
export OPENAI_MODEL='gpt-5.6'
export OPENAI_TRANSCRIBE_MODEL='gpt-4o-transcribe'
export EAH_OPENAI_STORE=false
uv run eah doctor
uv run eah serve
```

API key, model access와 network availability를 staging에서 확인한다. unit/integration/CI는 fake client를 사용하므로 실제 account 권한, quota, latency와 model behavior를 증명하지 않는다. provider timeout과 retry는 bounded이며 Action 실행 이후 모델 retry로 동일 Action을 실행하지 않는다.

OpenAI 장애 시 새 자연어 planning/STT는 실패할 수 있다. explicit `/stop`, `/emergency-stop`, CLI safety command와 recognized text fast path는 AI Provider를 기다리지 않는다. 물리 E-Stop은 gateway/network 상태와 독립적이어야 한다.

## Public bind와 인증

non-loopback host는 `EAH_API_TOKEN` 없이는 startup이 실패한다.

```bash
export EAH_HOST=0.0.0.0
export EAH_API_TOKEN='long-random-secret'
uv run eah serve
```

UI와 `/docs`를 포함한 모든 HTTP path에 Bearer header가 필요하다.

```bash
curl --fail \
  -H "Authorization: Bearer ${EAH_API_TOKEN}" \
  http://127.0.0.1:8000/ready
```

EAH는 TLS를 직접 종료하지 않는다. public/non-local 배포는 TLS reverse proxy, token header 전달, request/connection rate limit, network ACL와 secret rotation을 구성한다. CORS는 기본 비활성이다. 하나의 bearer token만 사용하므로 multi-user RBAC가 필요한 환경에는 그대로 노출하지 않는다.

정적 frontend에는 token 입력 UI가 없고 bundle에 token을 넣어서는 안 된다. 인증된 remote UI는 reverse proxy가 별도 사용자 인증을 수행하고 upstream 요청에 gateway bearer를 주입하는 형태로 배포한다. token을 URL query나 browser console에 넣지 않는다.

## Docker Compose

기본 compose는 simulator/process 전용이며 non-root user, read-only root filesystem, dropped Linux capabilities와 persistent SQLite volume을 사용한다.

```bash
docker compose config
docker compose up --build -d
docker compose ps
curl --fail http://127.0.0.1:8000/health
docker compose logs --tail=100 gateway
```

repository의 compose는 Linux `network_mode: host`를 사용하고 container gateway를 `127.0.0.1:8000`에 bind한다. 따라서 host loopback에서 UI와 health/readiness를 인증 없이 사용할 수 있고 외부 interface에는 listen하지 않는다. Docker Desktop의 host networking 지원과 보안 의미는 환경별로 다를 수 있으므로 Linux 외 환경에서는 `docker compose config`와 실제 socket binding을 확인한다.

SQLite는 named volume `eah-data`에 저장된다. OpenAI key는 build argument/image에 넣지 않고 runtime environment/secret으로만 주입한다. `/dev/tty*` mount는 기본 비활성이고 ROS 2 runtime은 별도 host 또는 image가 필요하다. 외부 bind가 필요한 별도 compose override에서는 `EAH_API_TOKEN`과 앞 절의 TLS/authenticated reverse proxy를 함께 적용한다.

## 상태, Action과 event 관측

```bash
uv run eah devices list
uv run eah devices state sim-01
uv run eah actions get ACTION_ID
curl -N http://127.0.0.1:8000/api/v1/events
```

SSE는 `action.status_changed`, `action.progress`, `policy.decision`, `confirmation.required`, execution/safety/device/adapter event를 전달하고 15초 heartbeat를 보낸다. SSE는 durable queue가 아니므로 연결 중 놓친 최종 상태는 `GET /api/v1/actions/{id}`와 audit endpoint로 복구한다.

JSON logging은 timestamp, level과 structured event/context를 사용하고 nested `authorization`, `api_key`, `openai_api_key`, `confirmation_token`, `token`, `raw_audio` key를 redact한다. 자유 형식 message에 secret을 직접 포함시키지 않는다. raw audio는 저장하지 않으며 transcript/command는 audit DB에 저장되므로 개인정보 보존 정책과 DB access control을 적용한다.

## Confirmation 운영

confirmation token은 발급 응답에서만 한 번 표시된다. DB에는 hash만 저장한다.

- token을 URL, access log, shell history 또는 issue tracker에 넣지 않는다.
- UI는 expiry를 표시하고 body로만 제출한다.
- replay, expiry, binding/policy mismatch는 새 confirmation을 발급받아야 한다.
- confirmation 직후 fresh state revalidation이 실패하면 Action을 다시 요청하기 전에 거부 원인을 해결한다.
- E-Stop reset을 confirmation으로 처리하지 않는다.

## Stop/E-Stop incident procedure

위험이 의심되면 AI 결과, 일반 queue 또는 confirmation을 기다리지 않는다.

1. 가능한 가장 가까운 물리 E-Stop을 누른다.
2. gateway가 reachable하면 별도 local path를 추가로 호출한다.

```bash
uv run eah safety emergency-stop sim-01
# 또는
curl --fail-with-body -X POST \
  http://127.0.0.1:8000/api/v1/devices/sim-01/emergency-stop
```

3. device의 physical/local indicator에서 actuator safe state와 latch를 확인한다.
4. `eah audit export --format jsonl`과 gateway/controller logs를 보존한다.
5. root cause와 local safety controller를 확인하기 전 reset하거나 재가동하지 않는다.

일반 중지만 필요하면 `eah safety stop sim-01` 또는 `/stop`을 사용한다. 이것은 현재 motion을 중지하지만 E-Stop latch를 만들지 않는다.

E-Stop reset HTTP endpoint와 웹 버튼은 없다. simulator 개발 환경에서만 다음을 허용한다.

```bash
uv run eah safety reset-estop sim-01 --simulator-only
```

production simulator와 실제 장치는 이 CLI 개발 reset을 사용하지 않는다. 실제 장치는 adapter가 physical reset 상태를 확인하는 site-specific local workflow가 필요하다.

## Audit 검증과 export

```bash
uv run eah audit verify
uv run eah audit export --format jsonl --output eah-audit.jsonl
uv run eah audit show --action-id ACTION_ID
```

`audit verify`가 nonzero exit 또는 `valid=false`를 반환하면 sequence, previous hash와 event hash mismatch 위치를 incident로 기록하고 원본 DB를 변경하지 않는다. JSONL을 별도 append-only/WORM 위치로 주기적으로 export하고 접근 권한과 retention을 운영한다.

hash chain은 tamper-evident일 뿐 서명되지 않았다. DB writer를 탈취한 공격자는 chain 전체를 다시 계산할 수 있으므로 외부 export의 hash/timestamp와 backup access control이 필요하다.

## SQLite 운영

SQLite connection은 WAL, `foreign_keys=ON`, 5초 busy timeout과 `synchronous=NORMAL`을 적용한다. DB parent directory와 volume은 gateway user만 쓰도록 제한한다.

- live DB 파일만 단순 복사하면 WAL의 최신 transaction을 놓칠 수 있다.
- SQLite online backup API/CLI를 사용하거나 gateway를 정상 종료한 뒤 DB와 필요한 WAL 상태를 일관되게 백업한다.
- restore rehearsal은 별도 경로에서 수행하고 production DB를 덮어쓰지 않는다.
- schema upgrade 전에 backup, audit verify와 Alembic current/head를 기록한다.
- raw audio는 DB에 넣지 않지만 command/transcript/action/result/audit에는 민감 정보가 있을 수 있다.

현재 구현은 single-process SQLite deployment를 목표로 한다. Audit append ordering lock은 한 process 안에서 공유된다. 여러 gateway process가 같은 SQLite DB에 동시에 쓰는 topology는 검증되지 않았으므로 사용하지 않는다.

## 정상 종료

Uvicorn이 SIGINT/SIGTERM을 받으면 FastAPI lifespan cleanup이 `ApplicationContext.close()`를 호출한다. Supervisor는 다음 순서로 bounded shutdown을 수행한다.

1. 새 normal Action 수락 중지
2. active Action adapter cancel 및 task cancel
3. primary/secondary Adapter `stop_all`
4. Adapter disconnect와 connection event
5. timeout 이후 남은 task cancel
6. DB engine dispose

정상 종료 로그와 device의 실제 safe state를 확인한다. OS kill -9, power loss 또는 Python runtime failure에서는 이 sequence가 실행되지 않을 수 있으므로 local controller watchdog와 physical E-Stop이 필수다.

## Upgrade와 rollback

1. staging에서 `make verify`, firmware build 가능 여부와 device-specific integration test를 실행한다.
2. production audit verify/export와 DB backup을 완료한다.
3. device를 local safe state로 두고 gateway를 정상 종료한다.
4. `uv sync --frozen --all-extras`, `alembic upgrade head`, Registry/doctor를 실행한다.
5. simulator smoke 후 controlled device state/read-only test, Stop/E-Stop acceptance를 수행한다.
6. motion을 단계적으로 활성화하고 confirmation/verification/audit를 확인한다.

Alembic downgrade는 데이터 손실 가능성이 있으므로 자동 rollback 절차로 사용하지 않는다. 이전 application과 schema compatibility가 검증되지 않았다면 backup에서 별도 restore 계획을 사용한다.

## 장애 진단

| 증상 | 확인 |
|---|---|
| startup이 public bind를 거부 | `EAH_API_TOKEN` 설정 여부; secret 값 자체는 출력하지 않음 |
| `/health` 200, `/ready` not ready | DB write/path, Registry validation, enabled simulator online |
| OpenAI command 실패 | provider mode/key presence, network/quota/model access; local safety path도 별도 확인 |
| confirmation 409 | expiry, replay, action status, policy/state change; token을 log에 남기지 않음 |
| motion rejected | rule IDs의 offline/E-Stop/controller/obstacle/health/concurrency 상태 |
| diagnostics 실패 | `eah doctor`, process task executable/file ownership/permissions, output/timeout |
| Serial offline | heartbeat, CRC/sequence/request ID, port permission와 MCU watchdog |
| ROS dependency error | `rclpy`/interfaces 설치와 environment sourcing; fake test와 실제 graph 구분 |
| audit verify 실패 | mismatch sequence와 DB/export 보존 후 incident handling |

## 정기 검증

```bash
uv run eah doctor
uv run eah capabilities validate
uv run eah audit verify
uv run eah demo
```

`eah demo`는 development simulator DB에 audit/action을 추가하고 마지막에 E-Stop을 latch한다. production device validation 대신 사용하지 말고 별도 simulator data store에서 실행한다.
