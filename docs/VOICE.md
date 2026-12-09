# D9 음성 입력과 읽어 주기

음성 기능은 기본적으로 꺼져 있습니다. `VOICE_ENABLED=1`을 설정하기 전에는 `/api/voice/*`가 모두 404를 반환하고 웹 화면에는 음성 컨트롤이 나타나지 않습니다. 기능을 켜고 STT/TTS 서버를 준비하는 일은 운영자가 결정하고 수행합니다. 이 작업은 음성 모델이나 서버를 설치하거나 운영 설정을 바꾸지 않습니다.

## 사용 흐름

- **말하기:** 로그인된 화면에서 버튼을 누르고 말한 뒤 놓으면 브라우저가 오디오를 `POST /api/voice/transcribe`로 보냅니다. 서버는 OpenAI 호환 `/audio/transcriptions`에 요청하고 결과 텍스트를 입력 초안에 채웁니다. 메시지는 자동 전송되지 않으므로 내용을 확인하고 사용자가 직접 보내야 합니다.
- **읽어 주기:** 마지막 완성 assistant 답변 옆의 컨트롤에서 `POST /api/voice/speak`를 호출해 OpenAI 호환 `/audio/speech`의 MP3 응답을 재생합니다. 요청 본문은 `TTS_MAX_CHARS` 글자로 자릅니다.
- **상태 확인:** 인증된 `GET /api/voice/status`는 활성 여부, STT/TTS 서버 설정 여부, 오디오 상한만 반환합니다. 서버 주소·API 키는 반환하지 않습니다. 비활성 상태의 상태 경로도 404입니다.

`POST` 요청은 현재 쿠키 세션의 CSRF 검증을 따릅니다. 프런트는 `morrow_csrf` 쿠키 값을 `X-CSRF-Token`에 넣습니다. 기존 호환 정책에 따라 명시적 Bearer 인증은 CSRF 예외입니다.

## 서버 설정

`STT_API_BASE`와 `TTS_API_BASE`에는 OpenAI 호환 API의 루트를 설정합니다(예: `/v1`까지). 앱은 각 루트 뒤에 `/audio/transcriptions` 또는 `/audio/speech`를 붙입니다. 기본 한국어 STT 예시는 운영자가 Qwen3-ASR 기반 호환 서버를 준비해 `<맥미니 STT 서버 주소>` 형태로 주소를 지정하는 것입니다. 한국어 TTS 후보는 Supertonic-3이며, 실제 품질·지연은 운영자가 측정해야 합니다. 이 저장소에는 서버 설치·실행 명령이나 비밀 값이 포함되지 않습니다.

| 변수 | 기본값 | 의미 |
|---|---:|---|
| `VOICE_ENABLED` | `0` | 전체 기능 kill switch. `1`일 때만 라우트/UI를 노출합니다. |
| `STT_API_BASE` | (없음) | OpenAI 호환 STT API 루트. 비어 있으면 전사 요청은 503입니다. |
| `STT_MODEL` | `whisper-1` | 업스트림 `/audio/transcriptions`에 보낼 모델 ID. |
| `STT_API_KEY` | (없음) | 업스트림이 요구할 때만 설정하며 Bearer 헤더로 보냅니다. |
| `STT_TIMEOUT_SECONDS` | `60` | STT 요청 시간 제한(1–300초). |
| `TTS_API_BASE` | (없음) | OpenAI 호환 TTS API 루트. 비어 있으면 합성 요청은 503입니다. |
| `TTS_MODEL` | `tts-1` | 업스트림 `/audio/speech`에 보낼 모델 ID. |
| `TTS_VOICE` | `alloy` | 업스트림에 보낼 음성 ID. |
| `TTS_API_KEY` | (없음) | 업스트림이 요구할 때만 설정하며 Bearer 헤더로 보냅니다. |
| `TTS_MAX_CHARS` | `1000` | 합성 입력 글자 상한(1–10000). 초과분은 잘립니다. |
| `VOICE_MAX_UPLOAD_BYTES` | `10485760` | 업로드 바이트 상한(기본 10 MiB). |
| `VOICE_MAX_AUDIO_SECONDS` | `120` | 컨테이너 메타데이터 또는 WebM Opus 블록 타임코드로 확인하는 오디오 길이 상한(초). |

## 개인정보·오류 처리

오디오와 전사 내용은 DB, 업로드 디렉터리, 감사 기록, 애플리케이션 로그에 기록하지 않습니다. 백엔드는 요청 처리가 끝나면 임시 업로드 객체를 닫습니다. 업스트림 본문·주소·인증 헤더는 오류 응답이나 애플리케이션 로그에 포함하지 않습니다. 오디오 형식이 지원되지 않거나 길이를 확인할 수 없으면 요청을 거부합니다. 테스트는 `httpx.MockTransport`와 가짜 응답만 사용하며 실제 음성 서버를 호출하지 않습니다.

브라우저의 마이크 권한이 필요합니다. `MediaRecorder`가 지원되는 WebM/MP4 계열 오디오를 제공해야 하며, 서버가 안전하게 길이를 계산할 수 없는 형식이나 코덱은 거부됩니다. 일반적인 WebM Opus 녹음은 `Duration` 메타데이터가 없어도 오디오 블록 타임코드로 길이를 확인합니다. 사용자는 전사된 초안을 보내기 전에 반드시 검토할 수 있습니다.
