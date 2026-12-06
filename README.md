# morrow — 개인 AI 비서 MVP

PRD를 바탕으로 만든 반응형 개인 AI 작업 공간입니다. 한국어 대화와 기록, 웹 검색 출처, 파일 업로드·요약, 사용자가 직접 관리하는 기억, 승인 기반 일정, 감사 기록을 제공합니다.

> **실제 Google Calendar 연결:** Google OAuth를 지원합니다. OAuth 자격증명이 설정되기 전까지는 연결 버튼이 비활성화되고 계정 승인 요청도 시작되지 않습니다. Google 일정 변경은 사용자가 각 일정 제안을 명시적으로 승인한 뒤에만 수행됩니다. 기존 로컬 데모 캘린더 API는 테스트·하위 호환 목적으로 남아 있습니다.

## 구성

- `backend/` — Python 3.11+ / FastAPI / SQLite API
- `backend/app/` — 앱 조립, 공통 도메인 로직, 기능별 API 라우터 및 SQLite 스키마 마이그레이션
- `frontend/` — TypeScript / Next.js 16.5 / React 19.2 웹앱
- 인증은 이메일과 PBKDF2-SHA256 비밀번호 해시를 사용하며, 서버 발급 opaque bearer 세션은 SQLite에 해시 형태로 저장합니다.
- 각 대화·기억·문서·일정·승인 요청은 계정 ID에 묶여 접근을 분리합니다.
- 파일은 서버 로컬 디스크에 보관하고 최대 크기는 10MB입니다. PDF, TXT, Markdown, CSV, JSON, DOCX 텍스트 추출을 지원하며 이미지 분석은 비전 모델 설정이 있을 때에만 실행됩니다.
- 웹 검색은 DuckDuckGo Instant Answer API 어댑터를 사용합니다. 검색 결과가 부족하거나 외부 API에 접근할 수 없으면 출처 기반 응답이 제한될 수 있습니다.
- 코딩 화면은 서버 모델로 코드 초안을 생성하고 브라우저 편집기에서 수정·복사할 수 있습니다. 생성한 임의 코드를 서버에서 실행하지 않습니다.
- 이미지 생성은 별도 이미지 API 자격증명이 있을 때만 요청 시 외부 API를 호출합니다. 모델 설정이 없으면 API와 화면의 핵심 흐름을 설명형 데모 응답으로 사용할 수 있습니다.
- 에이전트 화면은 오케스트레이터가 캘린더·코딩·이미지 담당 모의 작업자를 병렬로 실행하는 흐름을 보여줍니다. 이 전용 모의 경로는 Google Calendar나 유료 모델·이미지 API를 호출하지 않고, 일정·코드·이미지에 외부 변경도 하지 않습니다.

## 실행

필요 환경: Python 3.11 이상, Node.js 20.9 이상, npm.

터미널 1 — API:

```bash
cd /workspace/personal-agent-mvp/backend
python3 -m venv ../.venv
../.venv/bin/python -m pip install -r requirements.txt
../.venv/bin/uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

터미널 2 — 웹앱:

```bash
cd /workspace/personal-agent-mvp/frontend
npm install
npm run dev
```

브라우저에서 <http://localhost:3000>을 열고 이메일과 8자 이상의 비밀번호로 데모 계정을 만드세요. API 상태는 <http://localhost:8000/api/health>에서 확인할 수 있으며 Swagger 문서는 <http://localhost:8000/docs>에 있습니다.

원하면 저장소 루트에서 `./dev.sh`로 두 서버를 함께 실행할 수 있습니다. 이 스크립트는 Python 가상환경과 npm 의존성이 없으면 설치합니다.

## 선택 설정

백엔드 프로세스 환경 변수로 지정합니다. API 키는 브라우저에 노출되지 않습니다.

```bash
export OPENAI_API_KEY="..."
export OPENAI_API_BASE="https://api.openai.com/v1"
export OPENAI_MODEL="gpt-4o-mini"
```

### 로컬 모델(llama.cpp / Ollama / LM Studio)

API 키 없이 `OPENAI_API_BASE`(예: `http://127.0.0.1:8181/v1`)와 `OPENAI_MODEL`만 지정해도 모델이 설정된 것으로 취급합니다. 느린 로컬 모델을 위해 `OPENAI_TIMEOUT`(초, 기본 35)을 늘릴 수 있습니다. 스트리밍 응답에서는 전체 시간이 아니라 다음 토큰을 기다리는 최대 시간으로 적용됩니다. 전체 예시는 `backend/.env.example`을 참고하세요.

### 도구 호출 에이전트 (선택 기능)

`AGENT_MODE=off|auto`로 native function-calling 루프를 제어합니다. 기본값은 `off`이며, 이때 기존 채팅·키워드 검색·스트리밍 경로를 그대로 사용합니다. `auto`로 설정하면 OpenAI 호환 Chat Completions의 `tools`/`tool_calls`를 사용해 웹 검색, 내 문서 읽기, 기억 조회, 연결된 캘린더 조회, 일정 제안, 현재 시각 확인을 모델이 선택할 수 있습니다. `calendar_propose_event`의 `provider=auto`는 연결된 Google Calendar를 우선하고, 없으면 연결된 데모 캘린더를 선택합니다. 문서·기억은 현재 계정 소유 자료만 다루고 기억 사용이 꺼져 있으면 도구에서도 내용을 반환하지 않습니다.

기억 저장 제안, 일정 생성, 이미지 생성은 승인 요청만 만듭니다. 사용자가 승인하기 전에는 기억 저장, 캘린더 변경, 이미지 API 호출을 하지 않습니다. `AGENT_MAX_STEPS`는 도구 반복 상한(기본 6회, 허용 1–12), `AGENT_TOOL_TIMEOUT`은 도구별 시간 제한(기본 30초, 허용 1–180초)입니다. 서버 예시는 `backend/.env.example`에 있습니다.

`AGENT_MODE=auto`일 때 도구 없는 성공 응답은 첫 모델 답변을 그대로 사용해 불필요한 재호출을 하지 않습니다. 응답이 비었거나 provider 오류로 루프를 쓸 수 없을 때에만 경고·감사 기록을 남기고 기존 키워드 검색과 채팅 응답 경로로 폴백합니다. 도구 실행을 시작한 뒤 모델 응답이 중단되면 중복 실행을 피하기 위해 기존 경로를 다시 호출하지 않고 도구 내역과 중단 안내를 반환합니다.

`/api/chat/stream`은 `meta`/`delta`/`done` 외에 `tool_call`, `tool_result`, `approval_required`, 필요 시 `fallback` 이벤트를 보냅니다. 최종 답변의 `delta`는 upstream 스트림에서 받는 대로 전달하고, 도구 이벤트에는 0부터 시작하는 `step`과 배치 내 `index`가 포함됩니다. 도구 라운드나 폴백으로 판명되면 임시 텍스트는 지운 뒤 최종 응답을 저장합니다.

### 스트리밍 응답 (SSE)

- `POST /api/chat/stream` — `/api/chat/send`와 같은 입력, `text/event-stream` 응답. 이벤트: `meta`(conversation_id, sources), `delta`(text) 반복, 선택적 `tool_call`/`tool_result`/`approval_required`/`fallback`, 마지막 `done`(저장된 assistant 메시지; `/api/chat/send` 응답과 같은 형태). 완성된 답변은 스트림이 끝날 때 대화 기록에 저장됩니다.
- `POST /api/code/generate/stream` — 코드 초안 스트리밍. 이벤트: `delta` → `done`(answer) 또는 `error`.
- 기존 `/api/chat/send`, `/api/code/generate`는 그대로 유지됩니다(비스트리밍). 웹앱 채팅과 코드 화면은 스트리밍 엔드포인트를 사용합니다.

### 웹 검색 제공자

`SEARCH_PROVIDER`(쉼표 구분, 기본 `searxng,duckduckgo`)에 나열한 제공자를 **동시에** 조회해 URL 기준으로 중복을 제거하고 번갈아 합칩니다. 한 곳이 실패하거나 시간 초과되어도 나머지 결과를 사용하고, 모두 비면 DuckDuckGo Instant Answer로 마지막 대체합니다.

| 제공자 | 설정 | 비고 |
|---|---|---|
| `searxng` | `SEARXNG_URL` | 자체 SearXNG의 JSON API 사용 (`settings.yml`의 `search.formats`에 `json` 필요). 무료 |
| `duckduckgo` | 없음 | `ddgs` 라이브러리, API 키 불필요. 무료 |
| `brave` | `BRAVE_API_KEY` | 선택 사항 |
| `tavily` | `TAVILY_API_KEY` | 선택 사항 |
| `instant` | 없음 | 예전 Instant Answer API(영어 위주) |

추가 변수: `SEARCH_TIMEOUT`(제공자별 초, 기본 8), `SEARCH_MAX_RESULTS`(기본 6), `SEARCH_LANGUAGE`(기본 `ko-KR`), `SEARCH_REGION`(기본 `kr-kr`).

호환 제공자에서는 `OPENAI_API_BASE`를 해당 제공자의 `/v1` API 루트로 바꾸고, 사용 가능한 모델 이름을 `OPENAI_MODEL`로 지정하세요. API 키나 토큰은 로그·모델 프롬프트에 기록하지 않습니다.

### Google Calendar OAuth

Google Cloud Console에서 Calendar API를 활성화하고 OAuth 클라이언트 유형을 **Web application**으로 만드세요. 승인된 리디렉션 URI에는 아래 `GOOGLE_REDIRECT_URI` 값을 정확히 등록하고, 동의 화면의 테스트 사용자에도 연결할 Google 계정을 추가합니다. 필요한 권한은 `https://www.googleapis.com/auth/calendar.events.owned`입니다.

```bash
export GOOGLE_CLIENT_ID="<OAuth client ID>"
export GOOGLE_CLIENT_SECRET="<OAuth client secret>"
export GOOGLE_REDIRECT_URI="https://<backend-host>/api/integrations/google-calendar/callback"
export FRONTEND_URL="https://<frontend-host>/"
export GOOGLE_TOKEN_ENCRYPTION_KEY="$(./.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
```

키는 서버의 비밀 저장소에 보관하고, 같은 값으로 계속 유지하세요. 키를 잃거나 바꾸면 저장된 Google 토큰을 복호화할 수 없어 계정을 다시 연결해야 합니다. OAuth 콜백 URI는 공개 HTTPS 백엔드 주소여야 하며 Google Console 등록값과 완전히 일치해야 합니다. 연결은 사용자가 앱에서 **Google 연결**을 누를 때 시작됩니다.

### 그림 생성

별도 이미지 API 자격증명을 서버에 설정해야 합니다. 외부 이미지 API 요금은 그림 생성 버튼을 눌러 실제 생성을 요청했을 때 발생할 수 있으며, 앱 시작·화면 열기만으로는 생성 요청을 보내지 않습니다.

```bash
export IMAGE_API_KEY="<image provider API key>"
export IMAGE_API_BASE="https://api.openai.com/v1"
export IMAGE_MODEL="gpt-image-2.5-sunburst"
```

호환 제공자에 따라 `IMAGE_API_BASE`와 `IMAGE_MODEL`을 바꾸세요. `IMAGE_API_KEY`는 프런트엔드로 전달되지 않습니다.

#### 그림 모델 선택

그림 생성 화면의 **그림 모델** 드롭다운에서 생성할 때마다 모델을 고를 수 있고, 마지막 선택은 브라우저(localStorage)에 기억됩니다. `GET /api/images/models`가 선택 가능한 목록을 돌려주며, `POST /api/images/generate`는 선택 필드 `model`을 받습니다(목록에 없으면 400, 생략하면 `IMAGE_MODEL`).

- `IMAGE_API_BASE`를 직접 지정하고 `IMAGE_API_KEY`가 있으면 제공자의 `GET <base>/models`에서 목록을 가져옵니다. 기본 OpenAI 주소이면 `IMAGE_MODEL` 하나만 보입니다. 로컬 이미지 서버를 쓸 때는 `IMAGE_MODEL=z-image-turbo`처럼 기본 모델을 지정하면 드롭다운 맨 앞에 **기본**으로 표시됩니다(클라우드 OpenAI 기본값은 그대로 `gpt-image-2.5-sunburst`).
- `IMAGE_MODELS="flux2-klein,z-image-turbo=Z-Image,sdxl-turbo"`처럼 쉼표 목록(`id` 또는 `id=표시 이름`)을 주면 제공자 목록 대신 그 허용 목록을 씁니다. `IMAGE_MODEL`은 항상 포함됩니다.
- 알려진 로컬 모델(FLUX.2 Klein, Z-Image Turbo, SDXL-Turbo 등)은 한국어 이름·예상 시간이 표시되고, 중복 변형(Q4)은 `IMAGE_MODELS`에 직접 적지 않으면 숨겨집니다.
- `IMAGE_TIMEOUT`(초, 기본 180) — 제공자 응답 대기 시간. Z-Image처럼 느린 로컬 모델은 약 1분 30초 걸립니다. 앞단에 프록시가 있다면 그 타임아웃도 3분 이상으로 두세요(Caddy `reverse_proxy`는 기본 무제한, Next 개발/프로덕션 프록시는 `next.config.ts`에서 240초로 설정).

선택 환경 변수:

- `DATABASE_PATH` — SQLite DB 파일 경로 (기본 `backend/data/agent.sqlite3`)
- `UPLOAD_DIR` — 업로드 파일 경로 (기본 `backend/data/uploads`)
- `CORS_ORIGINS` — 쉼표로 구분한 허용 프런트엔드 origin 목록
- `NEXT_PUBLIC_API_URL` — 웹앱에서 접근할 백엔드 URL (기본 `http://localhost:8000`)
- `FRONTEND_URL` — OAuth 콜백 완료 후 돌려보낼 프런트엔드 URL
- `IMAGE_MODELS`, `IMAGE_TIMEOUT` — 위 "그림 모델 선택" 참고
- `GENERATED_IMAGE_DIR` — 생성 이미지 저장 위치 (기본 `backend/data/generated`)

SQLite 스키마는 `backend/app/migrations/`의 순번이 붙은 SQL 파일로 관리합니다. 기존 버전 미기록 DB에 대기 중인 마이그레이션이 적용되면, 적용 전에 DB 파일을 `<DATABASE_PATH 디렉터리>/backups/`에 `*.pre-migration-vNNNN-*.sqlite3` 이름으로 복사합니다. 이 백업은 SQLite 데이터베이스만 포함하며 업로드·생성 파일은 포함하지 않습니다.

## 테스트 및 빌드

```bash
cd /workspace/personal-agent-mvp/backend
../.venv/bin/python -m pytest -q

cd /workspace/personal-agent-mvp/frontend
npm run build
```

테스트는 인증·계정 격리, 데모 캘린더의 승인 흐름, Google OAuth 설정·범위·상태 생성, Google 일정의 승인 후 생성 및 재시도 중복 방지, 모의 오케스트레이터의 병렬 에이전트 분배와 외부 호출 차단, 코드 응답의 실행 비활성화, 자격증명이 없을 때 이미지 API 미호출, 기억 CRUD, 문서 업로드·삭제를 확인합니다. 테스트는 Google 계정 승인을 시작하거나 유료 이미지 API를 호출하지 않습니다.
GitHub Actions는 백엔드 테스트와 프런트엔드 타입 검사·프로덕션 빌드를 push 및 pull request에서 실행합니다.

## 사용 흐름

1. 계정을 만들고 대화를 시작합니다. “검색”, “최신”, “출처” 등이 포함된 요청은 백엔드에서 검색 어댑터를 호출하고, 반환된 링크를 메시지의 출처 카드로 보여줍니다.
2. 문서를 첨부하면 저장 후 추출 텍스트를 대화 문맥에 포함합니다. 업로드한 파일은 문서 목록에 남으며, 사용자가 직접 삭제할 수 있습니다.
3. 기억 탭에서 기억을 추가·수정·삭제하고 사용 여부를 전환합니다. 꺼도 이미 저장한 기억은 보존되지만 답변 문맥에 포함되지 않습니다.
4. 일정 탭에서 OAuth를 설정한 뒤 Google Calendar를 연결하고 일정을 제안합니다. 미리보기에서 승인한 경우에만 Google 이벤트가 생성됩니다. 거절·승인 이력은 계정별 감사 기록에 남습니다.
5. 코딩 탭에서 언어와 요구사항을 입력해 코드 초안을 만들고 편집·복사합니다. 생성 코드 실행은 지원하지 않습니다. 그림 생성 탭은 별도 이미지 API 자격증명을 설정한 뒤 사용하며, 요청당 제공자 요금이 발생할 수 있습니다.
6. 에이전트 탭에서 작업 요청과 담당자(캘린더·코딩·이미지)를 선택해 위임 흐름을 확인합니다. 현재는 로컬 모의 실행으로 결과 카드와 감사 기록만 남기며, Google 계정 연결·유료 API 호출·캘린더 변경·코드 실행·이미지 생성은 하지 않습니다.
7. 설정에서 JSON 데이터 내보내기, 로그아웃, 계정/데이터 삭제, 최근 활동을 이용할 수 있습니다. JSON 내보내기에는 문서 텍스트와 메타데이터가 포함되며 원본 파일 바이너리는 포함하지 않습니다.

## 의도적인 MVP 제한과 후속 작업

- 세션은 bearer 토큰을 사용해 프런트엔드 브라우저 저장소에 보관합니다. 운영 서비스에서는 보안 속성이 있는 HttpOnly 쿠키, CSRF 보호, 이메일 검증, 비밀번호 재설정, 속도 제한, 토큰 회전이 필요합니다.
- OAuth 연결은 개인용 MVP 구현입니다. 외부 배포 전 Google 검증·동의화면, TLS, 비밀 저장소, 운영자 접근 통제, 개인정보 고지 및 보안 검토가 필요합니다. 메일 발송/검색, 예약 큐, 푸시 알림, 다중 기기 동기화는 포함하지 않았습니다.
- 문서 인용은 업로드 파일 단위로 표시하며, 검색 API가 반환하는 자료는 제목·스니펫·링크 수준입니다. 검색 페이지 전체를 수집하지 않습니다.
- AI API가 비활성화되어 있을 때 로컬 대체 응답은 범용 대화 모델을 대체하지 않습니다. 동작 가능한 프로토타입이며 정식 출시 품질을 보장하지 않습니다.
