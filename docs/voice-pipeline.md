# 음성 파이프라인

EAH의 기본 음성 경로는 브라우저 push-to-talk 녹음 → 서버 파일 전사 → 기존 텍스트 명령 서비스 → 브라우저 `speechSynthesis`의 chained pipeline이다. 실시간 음성 세션이 별도의 장치 실행 경로를 갖지 않으므로 음성 명령도 Capability Registry, 로컬 Policy Engine, confirmation, Execution Supervisor를 그대로 통과한다.

## 요청 경계

- 웹 UI는 기본 최대 녹음 시간 15초를 timer로 제한하고 측정한 `duration_seconds`를 multipart field로 보낸다. 서버 입력 모델은 값이 유한한 0~60초인지 확인하고 transcription provider는 배포 한도(기본 15초)를 검사한다. 현재 endpoint는 encoded media duration을 직접 분석하지 않으므로 신뢰할 수 없는 client에도 실제 길이를 강제해야 하는 배포는 ingress에서 검증된 media probe 또는 transcode를 추가해야 한다.
- 기본 최대 바이트 수는 배포 설정으로 제한한다.
- 허용 MIME은 `audio/webm`, `audio/wav`, `audio/mpeg`, `audio/mp4`, `audio/ogg`뿐이다.
- 빈 audio와 빈 transcript를 거부한다.
- raw audio는 로그, DB, 감사 이벤트 또는 영구 파일에 저장하지 않는다. multipart `UploadFile`은 request 동안 임시 spool을 사용할 수 있으며 endpoint는 `finally`에서 이를 닫는다. provider에는 bytes만 전달한다.
- 업로드 파일명이나 경로는 provider 입력으로 사용하지 않는다. MIME에 따라 서버가 고정 파일명을 만든다.
- OpenAI API key는 서버에만 있으며 browser bundle, API response, log에 포함하지 않는다.

`TranscriptionProvider`는 `OpenAITranscriptionProvider`와 `MockTranscriptionProvider`로 구현된다. Mock transcript는 테스트 조립 시 dependency injection으로만 주입하며 HTTP header나 사용자 입력으로 바꾸지 않는다. TTS 실패는 이미 기록된 action 상태를 바꾸지 않는다.

현재 `/api/v1/commands/voice`는 전사 후 `voice.transcribed` SSE를 먼저 publish하고 command service를 호출하며, 처리 결과에도 transcript를 담아 반환한다. UI는 SSE 수신 시 transcript를 갱신하고 응답 수신 시 다시 보완한다. 서버의 event publish 순서는 command 실행보다 앞서지만 브라우저가 이를 전달받아 렌더링했다는 acknowledgement는 없다. 그래서 motion은 confirmation 화면에서 실행 전에 transcript를 확인할 수 있지만, confirmation이 필요 없는 조회·저위험 action은 브라우저가 transcript를 렌더링하기 전에 실행될 수 있다. 모든 action에 대해 실행 전 transcript 확인이 필요한 배포는 전사 preview와 명시적 command 제출을 분리해야 한다.

## 정지 우선 경로

전사 직후 GPT 호출 전에 `match_fast_path()`가 정규화된 전체 발화와 제한된 명령 패턴을 검사한다. `멈춰`, `정지해`, `stop`, `비상 정지해`, `emergency stop`은 각각 로컬 stop 또는 emergency-stop 경로로 전달된다. 단순 substring 검색을 사용하지 않으므로 `정지 기능이 뭐야?`, `멈추지 말고 계속해`, `정지 버튼 상태 알려줘`는 실행되지 않는다.

Emergency stop은 OpenAI 응답, confirmation, 일반 실행 큐, 일반 장치 lock, 음성 합성을 기다리지 않는다. UI에는 reset 기능을 제공하지 않으며 simulator reset도 명시적인 로컬 개발 CLI에서만 허용한다.

## OpenAI 전사

서버는 공식 Python SDK의 비동기 `audio.transcriptions.create`에 고정된 model 설정, MIME에서 파생한 파일명, bounded timeout을 전달한다. 재시도 수는 작게 제한되고 model 및 timeout은 신뢰된 배포 설정에서만 온다. 네트워크 오류나 TTS 오류는 stop/emergency-stop 로컬 경로를 막지 않는다.

이 파이프라인은 hard real-time 또는 safety-rated 음성 제어가 아니다. 잘못된 전사 가능성을 전제로 motion은 로컬 Policy confirmation을 거치며 물리 E-Stop과 장치 제어기 안전 기능은 독립적으로 유지해야 한다.

## 공식 참고 문서

- [Voice agents](https://developers.openai.com/api/docs/guides/voice-agents)
- [File transcription](https://developers.openai.com/api/docs/guides/speech-to-text)
- [Function calling](https://developers.openai.com/api/docs/guides/function-calling)
