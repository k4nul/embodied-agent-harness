# Embodied Agent Harness 한국어 안내

이 문서는 안전한 로컬 시작을 위한 요약입니다. 전체 설계, adapter와 운영 절차는
[원본 README](../../README.md)를 확인하세요.

## 목적

Embodied Agent Harness(`eah`)는 text 또는 push-to-talk 요청을 등록된 고수준 device
capability 하나로 연결하는 정책 기반 실행 gateway입니다. 모델은 tool과 구조화된 인수만
제안하며, 로컬 registry·policy engine·supervisor·adapter가 검증, 확인, 실행, 취소,
결과 검증과 감사를 소유합니다.

## 빠른 시작

Python 3.12 이상과 `uv`가 필요합니다. 기본 Mock AI와 simulator는 API key나 hardware 없이
동작합니다.

```bash
uv sync --all-extras
uv run alembic upgrade head
uv run eah doctor
uv run eah demo
uv run eah serve
```

UI는 <http://127.0.0.1:8000/>, API 문서는 <http://127.0.0.1:8000/docs>에서 엽니다.

## 주요 기능

- strict schema를 사용하는 단일 capability 계획과 로컬 재검증
- risk·device state 기반 정책, 1회용 confirmation과 실행 직전 재평가
- 모델과 일반 queue를 우회하는 Stop·Emergency Stop 경로
- simulator, 신뢰된 process task, Serial, ROS 2 adapter 경계
- timeout·cancel·verification을 관리하는 device별 실행 supervisor
- SQLite action 상태와 hash-chain 기반 tamper-evident audit

## 설정·운영·안전

기본 AI provider는 `mock`이고 서버는 `127.0.0.1`에 바인딩됩니다. OpenAI mode를 선택할
경우 API key와 model 설정은 서버 secret으로만 주입하고 browser, response 또는 audit에
기록하지 마세요. non-loopback 배포에는 API token, TLS reverse proxy, rate limit과 네트워크
접근 제어가 필요합니다.

이 프로젝트는 safety-certified 또는 hard-real-time 제어기가 아닙니다. 물리 E-Stop,
watchdog, 충돌 방지, 전류·토크 제한은 MCU·PLC·ROS controller·motor driver 계층에서
독립적으로 보장해야 합니다. 모델 입력으로 임의 shell/Python, 실행 경로, working directory,
환경 변수 또는 subprocess 구성을 만들지 마세요.

## 검증

```bash
make verify
git diff --check
```

`make verify`는 Ruff, strict mypy, coverage 기준 pytest, capability 검증, doctor, demo와 audit
chain 검사를 실행합니다. 실제 OpenAI, ROS 2 graph, Serial hardware나 firmware 검증을 실행하지
않았다면 성공했다고 주장하지 마세요.
