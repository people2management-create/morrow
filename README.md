# morrow — 개인 AI 비서

로컬 우선의 개인 AI 작업 공간입니다. 한국어 대화(SSE 스트리밍), 무료 웹 검색(SearXNG + DuckDuckGo 병렬), 문서 RAG(FTS5 + 선택적 벡터 검색), 검색형 기억과 대화 검색, 승인 기반 Google/데모 캘린더, 예약 작업·알림, 로컬 이미지 생성, 감사 기록을 제공합니다.

채팅의 도구 호출 에이전트 루프(도구 레지스트리 + 쓰기 도구 승인 게이트)는 `AGENT_MODE=off|auto`로 켜고 끕니다. **저장소 기본값은 `off`** 입니다(운영 값은 운영자가 정합니다). 예약 작업·MCP·샌드박스·웹 푸시·백그라운드 작업·주제/시간축 기억·브라우저 자동화·비밀 금고·판단 모델·답변 점검은 모두 **기본 off** 플래그 뒤에 있습니다. 아래 「현재 기능」의 각 항목에 켜는 변수를 적었습니다.

기능 공백·남은 구현·다음 웨이브는 [docs/ROADMAP_FOR_CUE.md](docs/ROADMAP_FOR_CUE.md)의 「남은 구현」 절을 봅니다. 모든 환경 변수의 기본값은 [`backend/.env.example`](backend/.env.example)이 기준이며, `backend/test_env_docs.py`가 코드가 읽는 키와 이 파일이 어긋나면 CI에서 실패합니다.

> **Google Calendar:** OAuth 자격 증명이 설정되기 전까지는 연결 버튼이 비활성화됩니다. Google 일정 변경은 사용자가 각 제안을 승인한 뒤에만 수행됩니다. 로컬 데모 캘린더 API는 테스트·하위 호환용으로 남아 있습니다.

## 현재 기능

- **채팅과 기록** — 대화별 메시지 기록, `POST /api/chat/stream` SSE(`meta` / `delta` / `clear` / `done`, 에이전트 모드에서는 `tool_call` / `tool_result` / `approval_required`). 비스트리밍 `POST /api/chat/send`도 유지합니다. 어시스턴트 답변의 Markdown 표를 렌더링합니다.
- **대화 컨텍스트 압축 (P1-6)** — `CONTEXT_MAX_TOKENS>0`일 때 오래된 대화를 요약해 예산 안에 맞춥니다. 기본 `0`은 최근 12개 메시지 유지(기존 동작).
- **웹 검색·웹 페이지 읽기 (#93)** — `SEARCH_PROVIDER` 쉼표 목록(기본 `searxng,duckduckgo`, `jina` 추가 가능)을 동시에 조회하고 URL 기준으로 합칩니다. 결과가 모두 비었을 때만 `SEARCH_FALLBACK_PROVIDER`를 조회하며, 운영은 DuckDuckGo를 이 폴백으로만 씁니다. SearXNG는 `SEARXNG_ENGINES`·`SEARXNG_CATEGORIES`를 그대로 전달합니다. `WEB_READ_ENABLED=1`(기본 `0`, 운영은 켬)이면 읽기 전용 도구 `read_web_page`가 공개 페이지 본문을 텍스트로 가져옵니다(설정은 아래 환경 변수 표). `AGENT_MODE=off`에서는 “검색”, “찾아”, “최신”, “출처” 같은 키워드가 있을 때 검색합니다. 출처 카드와 `[n]` 인용.
- **문서 RAG (P0-2)** — PDF, TXT, Markdown, CSV, JSON, DOCX, 이미지(PNG/JPG/WEBP/GIF) 업로드(최대 10MB). 긴 텍스트 문서는 한국어를 고려한 청크로 색인해 질문과 관련된 부분만 찾고, PDF는 페이지 출처를 표시합니다. 임베딩 서버(`EMBEDDINGS_API_BASE`)가 없거나 실패해도 SQLite FTS5/BM25 검색은 계속 동작하며, 회로 차단·자동 백필로 복구합니다.
- **문서 관련성 판단 (J3, shadow 전용)** — `RAG_JUDGE_MODE=shadow`와 `RAG_JUDGE_URL`을 설정하면 청크별 판단을 백그라운드로 기록만 합니다. 반환 결과는 바꾸지 않으며 `enforce`는 구현되지 않았습니다(입력해도 shadow로 낮춤). 기본 `off`.
- **답변 자체 점검 (J2b, shadow 전용)** — `AGENT_VERIFY=shadow`이면 답변 점검 결과를 주석으로만 기록하고 답변·SSE는 바꾸지 않습니다. 기본 `off`.
- **기억 (P0-4)** — 사용자가 직접 추가·수정·삭제, 사용 on/off. 질문과 관련된 활성 기억을 FTS5 + 벡터 검색(한국어 조사 일치 포함)으로 찾아 문맥에 넣습니다(`MEMORY_TOP_K`). 자동 기억 제안(`MEMORY_AUTO_PROPOSE=on`, 기본 `off`)은 승인 대기 제안만 만들고 거리 기반 중복 제거(`MEMORY_PROPOSE_DEDUP_DISTANCE`)를 거칩니다. 이전 대화 검색(`search_conversations`)도 제공합니다.
- **주제별·시간축 기억 (#5, 기본 off)** — `MEMORY_TOPICS_ENABLED=1`이면 `/api/memory/topics`·`/api/memory/episodes` API와 `search_memory_topics`·`search_memory_episodes`·`save_topic_memory`·`record_memory_episode` 도구, 채팅 문맥 주입이 켜집니다. 저장 도구는 승인 후에만 저장합니다. `MEMORY_EPISODE_AUTO_RECORD=1`(기본 `0`)은 컨텍스트 압축 때 에피소드를 자동 기록하며 `MEMORY_TOPICS_ENABLED=1`일 때만 동작합니다.
- **일정 (P1-4a)** — 데모 캘린더와 Google Calendar(`calendar.events.owned`). 조회(`calendar_list_events`), 빈 시간 찾기(`calendar_find_free_slots`), 충돌 확인(`calendar_check_conflicts`)은 읽기 도구이고, 생성(`calendar_propose_event`)은 항상 승인 후입니다. 캘린더가 연결되지 않았으면 구조화된 연결 안내를 돌려줍니다. 메일 읽기(P1-4b)는 아직 없습니다.
- **예약 작업·알림 (P1-2, 기본 off)** — `SCHEDULER_ENABLED=1`과 `AGENT_MODE=auto`가 필요합니다. `create_schedule` 도구는 승인 카드로 제안하고, `/api/schedules`·`/api/notifications`로 관리합니다. 실행 전 가벼운 HTTP 프리플라이트 조건(`SCHEDULER_PREFLIGHT_*`, PR #78)을 둘 수 있습니다.
- **웹 푸시·PWA (P1-3, 코드 기본 off)** — 백엔드 `PUSH_ENABLED=1`과 VAPID 키, 프런트 빌드 시 `NEXT_PUBLIC_PWA_ENABLED=1`이 필요합니다. 예약 알림은 제목만 푸시합니다. 운영은 2026-12-08에 켜서 안드로이드 크롬 실기기로 확인했습니다. 메시지 유효 시간(TTL)과 긴급도는 `PUSH_TTL_SECONDS`(기본 `86400`, 예전 60초 고정)와 `PUSH_URGENCY`(기본 `normal`)로 정하고, 설정 화면 「시험 알림 보내기」(`POST /api/push/test`, 30초에 1회)로 이 기기에 시험 푸시를 보낼 수 있습니다. 승인 대기·백그라운드 작업 종료 알림은 `PUSH_EVENTS_ENABLED=1`일 때만 가며, 화면에 보이는 정보가 없도록 **일반 문구 제목만** 담습니다(운영 켜기는 사용자 판단).
- **백그라운드 작업 (#3, 기본 off)** — `BACKGROUND_TASKS_ENABLED=1`(그리고 `AGENT_MODE=auto`)이면 `/api/tasks` API와 `start_background_task`·`check_background_task`·`control_background_task` 도구가 켜집니다. 구간마다 별도 작업자 프로세스에서 실행하고, 진행 중 조종(steer)·취소를 지원합니다.
- **MCP 클라이언트 (P1-1, 기본 off)** — `MCP_ENABLED=1`이면 사용자별 MCP 서버(Streamable HTTP, 관리자가 허용한 경우 stdio)를 등록하고 원격 도구를 승인 경로로 노출합니다. 서버 비밀 저장에는 `MCP_ENCRYPTION_KEY`가 필요합니다.
- **브라우저 자동화 + 비밀 금고 (#82, 기본 off)** — `BROWSER_ENABLED=1`이면 서버 측 브라우저 세션(`/api/browser/*`)과 `browser_open`·`browser_snapshot`·`browser_click`·`browser_type`·`browser_fill_secret`·`browser_request_handover`·`browser_resume`·`browser_close`와 금고 메타데이터 조회 `vault_list_logins`·`vault_list_cards` 도구가 켜집니다. 열기·스냅샷 외의 페이지 조작(클릭·입력·비밀 채우기·인계·닫기)은 승인 후에만 실행되고 페이지 내용은 비신뢰 데이터로 다룹니다. 실드라이버는 운영자가 Playwright를 따로 설치해야 합니다(`requirements.txt`에 없음). 비밀 금고(`/api/vault/*`, 로그인·카드 저장)는 `VAULT_ENCRYPTION_KEY`(Fernet)가 설정됐을 때만 켜지고(미설정 시 404) 결제 실행은 없습니다. 카드는 끝 4자리·브랜드·만료 같은 메타데이터만 저장하고 CVC/PAN은 저장하지 않습니다(`0024`). `VAULT_ENCRYPTION_KEYS`(쉼표 목록, 첫 키가 새 비밀을 암호화)로 키를 돌리고 `scripts/rotate_vault_keys.py`로 다시 암호화합니다. Chromium은 검증한 IP로 고정(PinnedProxy)해 DNS 리바인딩을 막고, 스크린샷 API는 없으며 `data-morrow-secret` 표식 필드는 캡처에서 가립니다. 켜기 전 실브라우저 스모크는 로드맵 D4-browser-smoke를 참고하세요. 자세한 내용은 [docs/BROWSER_AUTOMATION_VAULT.md](docs/BROWSER_AUTOMATION_VAULT.md).
- **코드 실행 샌드박스 (P1-7, 기본 off)** — `SANDBOX_ENABLED=true`이고 운영자가 이미지를 준비한 경우에만 `run_code` 도구가 등록됩니다. 기본은 승인 후 1회 실행, 네트워크 없음.
- **도구 실행 전 파라미터 가드 (PR #78)** — 쓰기·외부 도구 호출이나 승인 생성 직전에 사용자 요청과 인자의 날짜·금액 등을 대조합니다. `TOOL_GUARD_MODE=warn`(기본)은 감사만, `block`은 거부, `off`는 끔. `N일/주 뒤`·월말·다음 달 N일 같은 한국어 상대 날짜 후보를 인식하고(#86), 읽기 전용 리포트 `scripts/param_guard_report.py`(#89)로 오탐률을 집계해 `block` 전환 여부를 판단합니다.
- **이미지 생성** — OpenAI 호환 이미지 API. 화면에서 모델을 고를 수 있습니다. 코드의 `IMAGE_MODEL` 기본값은 `gpt-image-2.5-sunburst`(클라우드 OpenAI용)이고, 로컬 서버를 쓸 때는 보통 `IMAGE_MODEL=z-image-turbo`로 바꿉니다. 본인 이미지만, 확인 후에 삭제할 수 있습니다.
- **도구 호출 에이전트 (`AGENT_MODE`)** — `off`(기본)는 기존 키워드 검색·채팅 경로입니다. `auto`이면 모델이 `web_search`, `read_document`, `search_documents`, `list_memories`, `search_memories`, `save_memory_proposal`, `search_conversations`, `calendar_list_events`, `calendar_find_free_slots`, `calendar_check_conflicts`, `calendar_propose_event`, `create_schedule`, `generate_image`, `current_time`과 위 플래그로 켜지는 도구를 고릅니다. 쓰기·외부·실행 도구는 승인 전에는 실행되지 않습니다(`APPROVAL_POLICY=strict`만 지원). SSE 이벤트에는 `step`·`index`가 붙습니다.
- **관측** — 관리자용 `GET /api/admin/metrics`(기본 `METRICS_RANGE_DAYS=7`일), 도구 호출·승인·인젝션 의심 감사 로그. 프롬프트 본문은 저장하지 않습니다.
- **코드 초안** — 서버 모델로 초안 생성(스트리밍). 초안 생성 자체는 코드를 실행하지 않습니다. 실행은 위 샌드박스를 켠 경우의 `run_code`만 해당합니다.
- **에이전트 탭(시연) — 제거 완료 (D3-orchestrator-cleanup)** — 캘린더·코딩·이미지 모의 작업자를 병렬로 돌리던 예전 오케스트레이터 API(`/api/orchestrator/run`)와 화면의 시연 탭(`AgentWorkspace.tsx`)을 2026-12-09에 제거했습니다. 실제 도구 루프와는 원래 별개였고 외부 변경도 하지 않았습니다. 대체 기능은 없으며, 과거 감사 기록의 `orchestrator.completed` 항목은 문자열 그대로 「에이전트 작업 위임」으로 표시됩니다.

인증은 이메일 + PBKDF2-SHA256, opaque 세션(SQLite에 해시 저장, 14일)입니다. 웹 프런트는 HttpOnly 세션 쿠키 + CSRF 토큰을 쓰며(Track C2), 기존 Bearer 클라이언트 호환은 `AUTH_ALLOW_BEARER`(기본 `1`)로 유지합니다. 로그인 속도 제한·잠금, 가입 모드(`SIGNUP_MODE`), 초대, 관리자 CLI가 있습니다. 대화·기억·문서·일정·승인·생성 이미지는 계정별로 분리됩니다.

## 구성

- `backend/` — Python 3.11+ / FastAPI / SQLite. 진입점은 `uvicorn main:app`(`backend/main.py`가 `app`을 다시 내보냄).
- `backend/app/` — 앱 팩토리, 설정, 라우터, 도구 레지스트리, 에이전트 루프.
- `backend/app/migrations/` — 순번 SQL 마이그레이션. 시작 시 적용하고, 기존 DB는 적용 전 SQLite 백업 API로 `<DATABASE_PATH 디렉터리>/backups/agent.pre-migration-v<번호>-<시각>.sqlite3`에 복사합니다(WAL 모드에서도 안전). `PREMIGRATION_BACKUP_KEEP`(기본 `2`, `0` 이하면 정리 안 함)개만 남기고 오래된 것을 지웁니다. 이 백업은 SQLite만 포함하며 업로드·생성 파일은 포함하지 않습니다. 목록은 아래 「마이그레이션 목록」을 봅니다.
- `frontend/` — TypeScript / Next.js 16.5 / React 19.2. 개발·`next start`에서는 `/api/*`를 `API_PROXY_TARGET`(기본 `http://127.0.0.1:8000`)으로 넘깁니다.
- CI — GitHub Actions(`.github/workflows/ci.yml`): 백엔드 Ruff 최소 규칙(`ruff.toml`)과 `pytest`(`REQUIRE_SQLITE_VEC=1`; OpenAPI 경로 스냅샷·환경 변수 문서 대조 `test_env_docs.py` 포함), 프런트 `npm run typecheck`, Markdown 렌더링 테스트, `npm run build`.

## 로컬 실행

필요 환경: Python 3.11 이상, Node.js 20.9 이상, npm. 아래 경로는 저장소 루트 기준입니다.

터미널 1 — API:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
cd backend
../.venv/bin/uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

터미널 2 — 웹앱:

```bash
cd frontend
npm install
npm run dev
```

브라우저에서 <http://localhost:3000>을 열고 이메일과 8자 이상의 비밀번호로 계정을 만드세요. API 상태는 <http://localhost:8000/api/health>, Swagger는 <http://localhost:8000/docs>입니다.

저장소 루트의 `./dev.sh`로 두 서버를 함께 실행할 수도 있습니다. 가상환경과 `npm` 의존성이 없으면 설치합니다.

환경 변수는 **백엔드(및 필요하면 프런트) 프로세스 환경**에서 읽습니다. 앱이 `backend/.env.local`을 자동으로 로드하지는 않습니다. 예시를 `backend/.env.example`에서 복사한 뒤, 셸에서 `set -a && source backend/.env.local && set +a` 후 서버를 시작하거나, 프로세스 관리자가 env 파일을 주입하게 하세요. 시크릿을 저장소에 커밋하지 마세요.

## 환경 변수

키와 토큰은 브라우저·로그·모델 프롬프트에 넣지 않습니다. 아래 예시는 로컬 OpenAI 호환 서버용 자리 표시이며, 실제 비밀 값이나 개인 호스트 이름을 넣지 않았습니다.

### 채팅 모델

| 변수 | 기본값 | 설명 |
|---|---|---|
| `OPENAI_API_BASE` | (미설정 시 `https://api.openai.com/v1`) | OpenAI 호환 Chat Completions 루트(`/v1`). 로컬 llama.cpp / Lemonade / Ollama / LM Studio 등은 `http://127.0.0.1:8080/v1`처럼 지정합니다. 별칭 `OPENAI_BASE_URL`도 인정합니다. |
| `OPENAI_MODEL` | `gpt-4o-mini` | 모델 이름. 로컬 예: `Qwen4-35B-A3B-Q4_K_M`. |
| `OPENAI_API_KEY` | (없음) | 클라우드 키. `OPENAI_API_BASE`만 있으면 키가 없어도 모델이 설정된 것으로 봅니다. |
| `OPENAI_TIMEOUT` | `35` | 초. 비스트리밍은 전체 대기, 스트리밍은 다음 토큰을 기다리는 최대 시간. 느린 로컬 모델은 `120` 등을 권장합니다. |

로컬 예시:

```bash
export OPENAI_API_BASE="http://127.0.0.1:8080/v1"
export OPENAI_MODEL="Qwen4-35B-A3B-Q4_K_M"
export OPENAI_TIMEOUT="120"
# OPENAI_API_KEY 는 로컬 서버가 요구하지 않으면 생략
```

### 도구 호출 에이전트

| 변수 | 기본값 | 설명 |
|---|---|---|
| `AGENT_MODE` | `off` | `off` 또는 `auto`. 그 외 값은 `off`로 취급합니다. 실모델 스모크 전에는 `off`를 유지하세요. |
| `AGENT_MAX_STEPS` | `6` | 턴당 도구 라운드 상한(1–12). |
| `AGENT_TOOL_TIMEOUT` | `30` | 도구당 초(1–180). |
| `AGENT_TOOL_CONCURRENCY` | `1` | 한 모델 라운드에서 연속된 읽기 도구를 실행할 최대 동시성(1–8). `1`이면 기존 순차 동작입니다. 쓰기·외부 호출은 병렬화하지 않습니다. |

`auto`에서 도구가 없는 성공 응답은 첫 모델 답변을 그대로 사용합니다. 응답이 비었거나 provider가 tools를 지원하지 않을 때만 기존 경로로 폴백합니다.

`AGENT_TOOL_CONCURRENCY` 기본값 1은 N5 병렬 실행을 opt-in으로 유지합니다.

### 승인 정책 (H2)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `APPROVAL_POLICY` | `strict` | 유일하게 지원되는 정책입니다. 알 수 없는 값도 strict로 처리하고 경고를 기록합니다. |
| `APPROVAL_TTL_MINUTES` | `1440` | 대기 중 승인 만료 시간(분, 최대 10080). `0`이면 만료되지 않습니다. |

승인 만료는 목록을 조회하거나 승인·거절을 시도할 때 지연 평가됩니다. 기존 만료 정보가 없는 승인은 계속 유효합니다. 외부 콘텐츠 영향을 받은 도구 호출은 승인에 그 사실을 표시하고 감사 기록에 `tool_call_id`를 연결합니다. `AUTO_APPROVE_TOOLS`는 **지원하지 않으며**, 설정해도 무시되고 경고만 기록됩니다. 자동 승인은 구현하지 않습니다.

### 에이전트 루프 상한·최종 답 정제 (Track B / D1)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `AGENT_MAX_TOOL_CALLS` | `12` | 한 턴에서 실행할 도구 호출 수 상한(1–40). 잘못된 값은 12로 처리합니다. 상한 이후의 다음 모델 요청에는 도구 목록을 보내지 않습니다. |

상한에 도달하면 다음 요청에서 도구를 비활성화하고, 도구 없이 지금까지의 결과만으로 한국어 최종 답을 작성하라는 내부 안내를 한 번 전달합니다. 이 안내는 대화 기록에 저장하지 않습니다. 모델이 최종 답에 `<tool_call>`, `<function=…>`, `<tools>` 등의 XML 유사 도구 마크업을 섞어 내보내면 그 블록을 제거합니다. 정제 결과가 도구 라운드 이후 비어 있으면 도구 없는 요청을 한 번 더 시도하고, 여전히 비면 고정 안내를 반환합니다. 도구 호출 전 첫 답이 비는 경우에는 기존 `no_tool_calls` 폴백을 유지합니다.

스트리밍 에이전트가 도구 라운드 전에 임시 본문을 이미 보냈다면, `clear` 이벤트(`{"step": n, "reason": "tool_round"}`)로 그 본문을 지웁니다. 최종 답 정제로 이미 보낸 본문이 달라지면 `clear` 이벤트(`{"step": n, "reason": "sanitize"}`) 뒤에 정제된 답을 보냅니다. 도구가 없는 정상 턴에는 clear 이벤트가 없습니다.

### 웹 검색

| 변수 | 기본값 | 설명 |
|---|---|---|
| `SEARCH_PROVIDER` | `searxng,duckduckgo` | 쉼표 구분. 나열한 제공자를 동시에 조회합니다. `jina`, `searxng`, `duckduckgo`, `brave`, `tavily`, `instant`. |
| `SEARXNG_URL` | (빈 값) | SearXNG 주소. JSON 형식 필요(`settings.yml`의 `search.formats`에 `json`). 예: `http://127.0.0.1:10020`. |
| `BRAVE_API_KEY` | (없음) | 선택. `brave`를 넣을 때만. |
| `TAVILY_API_KEY` | (없음) | 선택. `tavily`를 넣을 때만. |
| `SEARCH_TIMEOUT` | `8` | 제공자별 초. |
| `SEARCH_MAX_RESULTS` | `6` | 제공자별 최대 결과. |
| `SEARCH_LANGUAGE` | `ko-KR` | SearXNG 언어. |
| `SEARCH_REGION` | `kr-kr` | DuckDuckGo 지역. |

모두 실패하거나 비면 DuckDuckGo Instant Answer로 한 번 더 대체합니다.

#### 웹 검색: Jina 제공자 · 폴백 · 페이지 읽기

| 변수 | 기본값 | 설명 |
|---|---|---|
| `JINA_API_KEY` | (없음) | 선택. `SEARCH_PROVIDER`에 `jina`를 넣으면 Jina Search(`s.jina.ai`)를 씁니다(`X-Respond-With: no-content`로 제목·주소·요약만 받아 1~2초). 한글 검색어에는 `SEARCH_LANGUAGE`에서 `hl`/`gl`(예: `ko`/`KR`)을 붙입니다. `read_web_page`의 Jina Reader에도 씁니다. 키는 헤더로만 보내고 로그에 남기지 않습니다. |
| `JINA_SEARCH_ENGINE` | (빈 값) | 선택. Jina `engine` 값(`google`·`bing`). 비우면 Jina 기본 순위(측정상 가장 좋음). SearXNG의 jina 엔진 기본값 `reader`는 순위가 크게 나빠 쓰지 않습니다. |
| `SEARCH_FALLBACK_PROVIDER` | (빈 값) | 쉼표 구분. `SEARCH_PROVIDER`의 결과가 모두 비었을 때만 조회할 제공자. 예: `SEARCH_PROVIDER=jina`, `SEARCH_FALLBACK_PROVIDER=searxng,duckduckgo`. |
| `SEARXNG_ENGINES` | (빈 값) | 선택. SearXNG `engines=`로 그대로 전달(예: `jina,bing`). 비우면 인스턴스 기본 엔진. |
| `SEARXNG_CATEGORIES` | (빈 값) | 선택. SearXNG `categories=`로 그대로 전달(예: `news`). |
| `WEB_READ_ENABLED` | `0` | `1`이면 에이전트 도구 `read_web_page`(읽기 전용)를 켭니다. 공개 페이지 본문을 텍스트로 가져오며, 결과는 웹 검색처럼 신뢰하지 않는 내용으로 감싸고 출처 카드로 인용합니다. 사설망·루프백·링크 로컬·메타데이터·tailnet(100.64.0.0/10) 주소와 http/https 외 주소는 어떤 경로로도 보내기 전에 거부합니다. |
| `WEB_READ_PROVIDER` | `jina,direct` | 읽기 순서. `jina`는 Jina Reader(`r.jina.ai`, 마크다운·이미지 제외, `JINA_API_KEY` 필요), `direct`는 이 서버에서 직접 GET(검증한 주소로 연결 고정, 리디렉션 3회까지 매번 재검증, 텍스트 형식만). |
| `WEB_READ_TIMEOUT` | `15` | 초(3~60). |
| `WEB_READ_MAX_CHARS` | `20000` | 모델에 넘기는 최대 글자 수(1000~100000). |
| `WEB_READ_MAX_BYTES` | `2000000` | 직접 읽기 최대 바이트(100000~10000000). |

### 인증·운영 보안 (Track C1)

기존 Bearer 세션은 계속 지원합니다(`AUTH_ALLOW_BEARER=1`). 로그인과 가입 실패는 IP와 정규화된 이메일 조합으로 계산하며, 기본은 10분 동안 5회 실패 후 15분 잠금입니다. 제한된 요청은 `429`와 `Retry-After`를 반환하고, 로그인 실패 문구는 이메일 존재 여부를 구분하지 않습니다. 로그인·중복 가입 검사는 대소문자를 구분하지 않으며, 기존 이메일 값은 일괄 변경하지 않습니다. 제한 상태는 프로세스 메모리에만 있으므로 여러 백엔드 인스턴스 사이에 공유되지는 않습니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `AUTH_RATE_LIMIT_FAILURES` | `5` | IP + 정규화 이메일별 허용할 실패 횟수. |
| `AUTH_RATE_LIMIT_WINDOW_SECONDS` | `600` | 슬라이딩 윈도 길이(초). |
| `AUTH_LOCKOUT_SECONDS` | `900` | 제한 후 잠금 시간(초). |
| `AUTH_TRUST_PROXY` | `0` | 기본은 직접 연결 IP만 사용합니다. 신뢰 프록시 뒤에서만 `1`로 설정하며, 전달 주소 선택은 아래 B13-ip 절을 따릅니다. |
| `AUTH_TRUSTED_PROXY_HOPS` | `1` | `X-Forwarded-For`에서 오른쪽부터 선택할 신뢰 홉 수(1–5). 헤더가 없거나 홉 수보다 짧으면 직접 연결 주소를 씁니다. |
| `SIGNUP_MODE` | `open` | `open`(기존 호환), `invite`(유효한 초대 필요), `closed`(가입 차단). 다른 값은 호환을 위해 `open`으로 처리합니다. |
| `AUTH_ALLOW_BEARER` | `1` | 기존 Bearer 클라이언트 호환을 유지합니다. 쿠키 인증이 별도 검증되기 전에는 `1`을 유지하세요. |

### Track B13-ip: 신뢰 프록시의 클라이언트 IP

`AUTH_TRUST_PROXY=0`이면 기존처럼 직접 연결 주소만 사용합니다. `1`일 때만 `X-Forwarded-For`를 읽고, `AUTH_TRUSTED_PROXY_HOPS`번째 주소를 오른쪽에서 선택합니다(기본 1, 범위 1–5). 헤더가 없거나 체인이 설정한 홉 수보다 짧거나 선택된 값이 유효한 IP 형식이 아니면 직접 연결 주소로 되돌아갑니다. 키 형식은 계속 `ip|정규화 이메일`입니다.

운영에서 신뢰를 켜기 전에는 활성 Caddy `reverse_proxy` 경로가 요청자가 보낸 `X-Forwarded-For` 값을 그대로 통과시키지 않고 신뢰할 수 있는 경로로 덮어쓰거나 정리하는지 확인하고, 백엔드에 프록시를 우회해 직접 접근할 수 없는지도 점검하세요. 위조된 선행 주소를 포함한 시험 요청으로 실제 전달 체인과 오른쪽부터의 홉 수가 예상과 일치하는지 확인합니다. 홉 수를 확신할 수 없으면 `AUTH_TRUST_PROXY=0`을 유지하세요. 이 설정 확인·활성화는 운영자가 수행합니다.

`SIGNUP_MODE=invite`에서는 관리자만 `POST /api/admin/invites`로 초대를 만들 수 있습니다. 요청 본문은 `{}` 또는 `{"expires_in_seconds": 604800}`이며, 만료 시간은 60초부터 90일까지입니다. 반환된 코드는 한 번만 표시되고 DB에는 SHA-256 해시만 저장됩니다. 가입 요청은 `invite_code`를 포함하며, 만료·재사용된 코드는 거부됩니다. `POST /api/auth/password`는 `current_password`와 `new_password`(최소 8자)를 받고 현재 세션을 유지하면서 다른 세션을 폐기합니다. `POST /api/auth/logout-all`은 현재 세션을 포함한 모든 세션을 폐기합니다. 성공 및 비밀번호 변경 실패는 감사 로그에 기록됩니다.

새 DB의 모든 계정은 기본 `user` 역할입니다. 초대 모드를 쓰기 전에 운영자가 명확히 지정한 기존 계정 하나를 첫 관리자로 승격하세요. DB 파일을 먼저 백업한 다음 저장소 루트에서 실제 계정 이메일로 아래 값을 바꾸고 실행합니다. `SELECT changes()`가 `1`인지, 마지막 조회가 해당 이메일의 `admin`인지 확인하세요. `0`이면 역할은 바뀌지 않았으므로 이메일을 확인하고 다시 실행합니다.

```bash
DB_PATH="${DATABASE_PATH:-backend/data/agent.sqlite3}"
sqlite3 "$DB_PATH" ".backup '$DB_PATH.before-admin-$(date +%Y%m%d%H%M%S)'"
sqlite3 "$DB_PATH" <<'SQL'
BEGIN IMMEDIATE;
UPDATE users SET role='admin' WHERE email='your-account@example.com';
SELECT changes();
SELECT email, role FROM users WHERE email='your-account@example.com';
COMMIT;
SQL
```

마이그레이션 `0005_auth_hardening.sql`은 기존 계정에 `user` 역할을 추가하고 초대 테이블을 만듭니다. 마이그레이션 러너는 적용 전 SQLite 백업을 생성합니다. FastAPI API 응답에는 CSP를 적용하고, Swagger 문서는 보고 전용 CSP로 유지합니다. Next 응답도 인라인 스크립트와 스트리밍 호환성을 우선해 CSP를 보고 전용으로 시작합니다. 이 C1에는 쿠키·CSRF·프런트의 `localStorage` 토큰 제거는 포함되지 않습니다.

### 세션 쿠키와 CSRF (Track C2)

브라우저는 로그인 후 `morrow_session` HttpOnly 쿠키를 사용하고, 앱 시작 때 `/api/me`로 세션을 복원합니다. 변경 요청은 읽을 수 있는 `morrow_csrf` 쿠키 값과 같은 `X-CSRF-Token` 헤더를 요구합니다. 프런트는 세션 토큰을 `localStorage`에 저장하지 않으며, API·SSE·이미지 요청은 same-origin 쿠키 자격 증명을 사용합니다. 기존 외부 클라이언트의 Bearer 토큰 응답·인증은 `AUTH_ALLOW_BEARER=1`인 동안 유지됩니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `AUTH_COOKIE_SECURE` | `auto` | `auto`는 HTTPS 요청 또는 `X-Forwarded-Proto: https`에서 Secure 쿠키를 설정합니다. 로컬 HTTP는 비-Secure이며, `1` 또는 `0`으로 강제할 수 있습니다. |

`POST/PUT/PATCH/DELETE` 쿠키 요청은 CSRF 헤더를 검증하고, Bearer 전용 요청과 GET은 이 검증에서 제외됩니다. 로그아웃은 서버 세션과 두 쿠키를 제거합니다. 배포 뒤 Tailscale `:8443`에서 로그인, 채팅 스트림, 이미지, 로그아웃을 실제 브라우저에서 확인해야 합니다.

### 이미지 생성

`IMAGE_API_KEY`가 없으면 생성 API는 503을 주고 외부 호출을 하지 않습니다. 로컬 이미지 서버(예: stable-diffusion.cpp의 OpenAI 호환 엔드포인트)도 이 변수가 필요합니다. 서버가 키를 검사하지 않으면 자리 표시 문자열이면 됩니다. 클라우드 요금은 생성 버튼을 눌렀을 때만 발생할 수 있습니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `IMAGE_API_BASE` | `https://api.openai.com/v1` | OpenAI 호환 이미지 API 루트. |
| `IMAGE_API_KEY` | (없음) | 이미지 전용. 채팅용 `OPENAI_API_KEY`와 자동으로 공유되지 않습니다. |
| `IMAGE_MODEL` | `gpt-image-2.5-sunburst` | 사용자가 모델을 고르지 않았을 때. 로컬에서는 보통 `z-image-turbo`. |
| `IMAGE_MODELS` | (없음) | 드롭다운 허용 목록(`id` 또는 `id=표시 이름`, 쉼표 구분). 있으면 제공자 `/models` 목록 대신 이 목록을 씁니다. `IMAGE_MODEL`은 항상 포함됩니다. |
| `IMAGE_TIMEOUT` | `180` | 제공자 대기 초. Z-Image Turbo는 약 90초가 걸릴 수 있습니다. |
| `GENERATED_IMAGE_DIR` | `backend/data/generated` | 생성 파일 저장 위치. |

로컬 예시:

```bash
export IMAGE_API_BASE="http://127.0.0.1:8090/v1"
export IMAGE_API_KEY="local"
export IMAGE_MODEL="z-image-turbo"
export IMAGE_MODELS="z-image-turbo=Z-Image Turbo,flux2-klein,sdxl-turbo"
export IMAGE_TIMEOUT="180"
```

`GET /api/images/models`가 선택 목록을 주고, `POST /api/images/generate`는 선택 필드 `model`을 받습니다(목록에 없으면 400). 마지막 선택은 브라우저 `localStorage`에 남습니다. 알려진 로컬 모델(FLUX.2 Klein, Z-Image Turbo, SDXL-Turbo 등)은 한국어 이름·예상 시간이 표시되고, Q4 변형은 `IMAGE_MODELS`에 직접 적지 않으면 숨깁니다. `DELETE /api/images/{image_id}?confirm=true`는 본인 이미지만 지우며, 경로 이탈은 거부합니다.

앞단 프록시가 있다면 타임아웃을 3분 이상으로 두세요. Next 개발/`next start` 프록시는 `next.config.ts`에서 240초입니다.

### Google Calendar

Google Cloud Console에서 Calendar API를 켜고 OAuth 클라이언트 유형을 **Web application**으로 만듭니다. 승인된 리디렉션 URI에 `GOOGLE_REDIRECT_URI`를 정확히 등록하고, 동의 화면의 테스트 사용자에 연결할 계정을 넣습니다. 범위는 `https://www.googleapis.com/auth/calendar.events.owned`입니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `GOOGLE_CLIENT_ID` | (없음) | OAuth 클라이언트 ID. |
| `GOOGLE_CLIENT_SECRET` | (없음) | OAuth 클라이언트 비밀. |
| `GOOGLE_REDIRECT_URI` | (없음) | 예: `https://<backend-host>/api/integrations/google-calendar/callback` |
| `GOOGLE_TOKEN_ENCRYPTION_KEY` | (없음) | Fernet 키. 같은 값으로 유지해야 저장된 토큰을 복호화할 수 있습니다. |
| `FRONTEND_URL` | `http://localhost:3000` | OAuth 완료 후 돌려보낼 프런트 URL. |

```bash
export GOOGLE_CLIENT_ID="<OAuth client ID>"
export GOOGLE_CLIENT_SECRET="<OAuth client secret>"
export GOOGLE_REDIRECT_URI="https://<backend-host>/api/integrations/google-calendar/callback"
export FRONTEND_URL="https://<frontend-host>/"
export GOOGLE_TOKEN_ENCRYPTION_KEY="$(.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
```

키를 잃거나 바꾸면 Google 계정을 다시 연결해야 합니다. 연결은 앱에서 **Google 연결**을 누를 때 시작됩니다.

### 데이터 · CORS · 프런트

| 변수 | 기본값 | 설명 |
|---|---|---|
| `DATABASE_PATH` | `backend/data/agent.sqlite3` | SQLite 파일. 마이그레이션 백업은 같은 디렉터리의 `backups/`. |
| `UPLOAD_DIR` | `backend/data/uploads` | 업로드 파일. |
| `CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | 허용 origin(쉼표 구분). 쿠키 세션을 위해 `allow_credentials`가 켜져 있으므로 신뢰하는 origin만 넣으세요. |
| `API_PROXY_TARGET` | `http://127.0.0.1:8000` | 프런트(`next dev` / `next start`)의 `/api/*` 프록시 대상. |
| `NEXT_PUBLIC_API_URL` | (빈 값) | 브라우저가 호출할 API 루트. 비어 있으면 같은 오리진의 `/api`(위의 리라이트)를 씁니다. 프런트를 백엔드와 따로 띄울 때만 예: `http://127.0.0.1:8000`. |

### 문서 검색(RAG)

문서 청크와 FTS5 인덱스는 같은 SQLite 데이터베이스에 저장됩니다. `sqlite-vec`를 사용할 수 있고 임베딩 제공자를 설정한 경우에는 벡터 검색 결과도 BM25 결과와 RRF로 합칩니다. 둘 중 하나가 없거나 실패해도 FTS5 검색을 사용할 수 있습니다. 기본 임베딩 모델 이름은 `bge-m3`지만 `EMBEDDINGS_API_BASE`는 비어 있으므로, 별도의 로컬 OpenAI 호환 임베딩 서버를 준비해 설정하기 전에는 모델 호출이 발생하지 않습니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `EMBEDDINGS_API_BASE` | (미설정) | OpenAI 호환 임베딩 API 루트(`/v1`). 미설정이면 FTS5/BM25만 사용합니다. |
| `EMBEDDINGS_API_KEY` | (없음) | 임베딩 서버가 키를 요구할 때만 설정합니다. |
| `EMBEDDINGS_MODEL` | `bge-m3` | 제공자에서 사용할 모델 이름. 기본 선택은 bge-m3 Q8_0, 1024차원입니다. |
| `EMBEDDINGS_DIM` | `1024` | 벡터 차원. |
| `RAG_CHUNK_TOKENS` | `400` | 청크 목표 크기. |
| `RAG_CHUNK_OVERLAP` | `60` | 인접 청크의 겹침 크기. |
| `RAG_TOP_K` | `6` | 기본 검색 결과 수. |
| `RAG_FULLTEXT_MAX_CHARS` | `8000` | 이 길이 이하 문서는 전문을 문맥에 넣을 수 있습니다. |
| `RAG_VECTOR_MAX_DISTANCE` | `1.0` | 정규화 L2 거리 상한. `off`, `none`, `disabled`는 필터를 끄며, 잘못된 값은 경고 후 `1.0`으로 처리합니다. |
| `RAG_VECTOR_BACKFILL_LIMIT` | `50` | 한 번의 백필에서 처리할 최대 문서 수(1–1000). |
| `RAG_BACKFILL_INTERVAL_SECONDS` | `180` | 누락 벡터 자동 백필 안전망 주기(초, 0–86400); `0`이면 주기 실행을 끕니다. |
| `RAG_BACKFILL_PROBE_MAX_SECONDS` | `600` | 유휴 복구 프로브의 지수 백오프 상한(초, 1–86400). |
| `LOG_LEVEL` | `INFO` | `morrow` 로거에 핸들러가 없을 때만 적용하는 로그 레벨. 루트 로거 설정은 바꾸지 않습니다. |

`POST /api/documents/{id}/reindex`로 색인을 재시도하고, `GET /api/documents/{id}/chunks`로 본인 문서의 색인 청크를 확인할 수 있습니다. `POST /api/search/documents`는 관련 발췌와 문서명·페이지 인용을 반환합니다. 업로드 성공은 임베딩 서비스의 가용성에 좌우되지 않습니다. 예시 환경 설정은 [`backend/.env.example`](backend/.env.example)을 참고하고, 임베딩 모델을 저장소에 커밋하지 마세요.

#### Track A — RAG reliability
검색 결과는 모델 문맥에 청크 전문(`RAG_CHUNK_MAX_CHARS`, 기본 2000자)을 전달하고, 출처 카드에는 질의어 중심의 약 300자 `snippet`만 표시합니다. 벡터 검색은 사용자·문서 접근 검사를 유지하면서 결과가 부족하면 KNN 후보 수를 두 배씩 늘려 `RAG_VECTOR_MAX_K`(기본 2000)까지 확인합니다. `RAG_VECTOR_MAX_DISTANCE` 기본 `1.0`에서 후보 거리가 상한을 넘으면 더 먼 KNN을 재조회하지 않습니다. 거리가 상한 이내인데 다른 사용자·문서 필터로 후보가 줄어든 경우에는 기존처럼 후보를 확장합니다.

질의 임베딩은 `EMBEDDINGS_QUERY_TIMEOUT`(기본 3초), 색인은 `EMBEDDINGS_INDEX_TIMEOUT`(기본 `EMBEDDINGS_TIMEOUT` 값, 기본 20초)을 사용합니다. 연속 실패 2회 후 기본 60초 동안 회로를 열어 질의에서 네트워크 호출 없이 FTS5로 대체하고, 이후 한 번의 복구 요청으로 회로를 닫습니다. 시작 시 `morrow` 로그에 벡터 저장소 사용 가능 여부, 임베딩 설정 여부, 거리 상한을 한 줄로 남깁니다. 임베딩 endpoint와 sqlite-vec이 준비되면 시작 백필에 더해 임베딩 회로 복구 때 비동기 백필을 예약하고, 기본 180초마다 누락 벡터를 다시 확인합니다. 문서 백필은 한 번에 하나만 실행되며 `RAG_VECTOR_BACKFILL_LIMIT`(기본 50)개까지만 시도합니다. 훅 예외는 다른 백필을 막지 않습니다. 한도 밖 문서는 계정별 `POST /api/documents/{id}/reindex`로 재색인할 수 있습니다. 이 저장소의 CI는 `REQUIRE_SQLITE_VEC=1`로 설정해 sqlite-vec 테스트 누락을 실패로 처리합니다.

#### Track E — RAG 상태와 복구
`GET /api/health`는 `vector_store.available`과 `embeddings.configured`/`embeddings.circuit`만 추가로 보여 줍니다. 주소, 모델 경로, 문서·청크 수는 노출하지 않습니다. `RAG_BACKFILL_INTERVAL_SECONDS=0`이면 주기 실행을 끄지만, 임베딩 회로 복구 때 예약되는 백필은 유지됩니다. `RAG_VECTOR_MAX_DISTANCE`는 `off`/`none`/`disabled`로 끌 수 있습니다.

#### Track E2 — 유휴 임베딩 복구
임베딩 회로가 열리면 회로 만료 시각보다 1초 뒤 단일 데몬 프로브가 예약됩니다. 대기 중인 문서 청크나 활성 기억이 없으면 임베딩 서버를 호출하지 않고 종료합니다. 대기 작업이 있으면 `ping` 질의를 한 번 보내며, 실패할 때는 회로 창 길이부터 두 배씩 늘려 `RAG_BACKFILL_PROBE_MAX_SECONDS`(기본 600초)까지 재시도합니다. 성공하면 기존 복구 리스너가 문서·기억 백필을 시작합니다. 프로브 타이머는 서버 종료 때 취소됩니다.

기본 거리 `1.0`의 근거는 로컬 bge-m3 Q8_0 임베딩의 **정규화 벡터 L2 거리** 실측입니다. 답이 있는 13개 질의의 정답 청크 거리는 최솟값 `0.778`, 중앙값 `0.914`, 최댓값 `0.969`였고, 답이 없는 8개 질의의 1위 거리는 최솟값 `0.933`, 중앙값 `1.106`, 최댓값 `1.227`이었습니다. `1.00`에서 정답은 `13/13` 유지되고 무관한 벡터 히트는 `1/8`이었습니다. 의역 8개는 top-6에서 `8/8`이었고, 제한을 끄면 `7/8`이었습니다. 다만 정답 최댓값과 임계값의 여유가 `0.03`뿐이며 표본도 작습니다. 실제 정답 최대 거리가 `1.0`에 가까워지면 `1.05`로 완화해 다시 측정하고, 임베딩 모델이나 양자화를 바꾼 뒤에도 재측정하세요.

회로가 열린 동안 하이브리드 검색 대신 FTS5만 쓰는 것은 의도된 B9 동작입니다. 운영자는 `EMBEDDINGS_BREAKER_SECONDS`(기본 60초)와 `EMBEDDINGS_BREAKER_FAILURES`(기본 2회)로 회로 설정을 조정할 수 있습니다.

#### Wave 5 J3 — 문서 관련성 판단(shadow 전용)

이 기능은 기본적으로 꺼져 있습니다(`RAG_JUDGE_MODE=off`). 운영자가 별도 `.env`에서 `RAG_JUDGE_MODE=shadow`와 `RAG_JUDGE_URL`을 설정하면, 검색 결과에 대해 Clef-flash 판단을 **백그라운드로** 요청합니다. `RAG_JUDGE_URL`은 운영자가 `<EVO-X2 tailnet 주소>`로 설정하며 저장소에는 실제 주소를 두지 않습니다. 요청에는 질문과 검색 청크가 포함되므로 신뢰하는 판단 서비스만 연결하세요. 선택적인 `RAG_JUDGE_API_KEY`도 저장소 밖의 환경 변수로만 제공합니다.

판단은 결과를 기록할 뿐 검색 결과를 걸러내거나 순서를 바꾸지 않습니다. `RAG_JUDGE_MODE=enforce`를 설정해도 `shadow`로 낮춰 처리합니다. 큐가 가득 차거나 판단 서비스·응답 처리·감사 기록이 실패해도 사용자 요청은 기다리지 않고 기존 검색 결과를 그대로 받습니다. 로그와 감사 기록에는 원문 질문·청크 텍스트·서비스 주소 대신 호출 시간, 점수와 청크 ID 같은 요약만 남깁니다. 임계값은 J1 벤치마크 기준 `0.5`이며 결과에는 적용되지 않습니다.

#### Wave 6 J3-perchunk — 청크별 병렬 판단(shadow 전용)

검색 결과 상위 `RAG_TOP_K`개까지를 **청크당 요청 하나씩** 판단하고, bounded thread pool로 병렬 처리합니다. 동시성은 `RAG_JUDGE_CONCURRENCY`(기본값은 `RAG_TOP_K`, 범위 1–20)로 제한합니다. 각 HTTP 요청은 `RAG_JUDGE_TIMEOUT`(기본 5초)을 따르고, 한 검색의 전체 판단 작업은 그 두 배를 넘지 않습니다. 서킷은 연속 3회 요청 실패 뒤 60초 동안 열리며, 만료 후 한 요청만 시험합니다. `GET /api/health`의 `rag_judge.circuit`은 `closed`, `open`, `half_open` 중 하나입니다. 감사 기록은 기존 `rag.judge.shadow` 액션과 요약 점수를 유지하면서 전체 상태·지연·질의 SHA-256 앞 12자·`request_shape=per_chunk` 및 청크별 상태를 추가합니다. 질의·답변·청크 원문과 서비스 주소는 기록하지 않으며, 응답과 검색 결과는 계속 불변입니다.

#### Wave 6 J2b-wiring — 답변 자체 점검(shadow 전용)

`AGENT_VERIFY` 기본값은 `off`이며, `shadow`일 때만 저장이 완료된 답변을 백그라운드에서 확인합니다. 기존 J3 `judge_answers` API 한 번으로 답변 모순 여부와 제공 근거의 지지 여부를 함께 평가합니다. 결과는 `answer.verify.shadow` 감사 이벤트와 `verify` 용도의 `llm_calls` 계측에만 남고, 답변 내용·메시지 필드·SSE 이벤트는 바뀌지 않습니다. 근거가 없거나 큐가 가득 차거나 판정·감사·계측에서 오류가 나도 fail-open으로 기존 응답을 유지합니다. 원문 질문·답변·근거는 로그나 감사 세부정보에 기록하지 않습니다. J2 평가 러너의 합성 라벨 64건은 `backend/`에서 `python -m evals.verifier_set.run --judge env`로 실행하며, 실제 서비스 연결은 명시적인 `VERIFIER_SET_ADAPTER`가 제공된 경우에만 이뤄집니다.

### Memory 2.0 (G1)

채팅은 질문과 관련된 활성 기억을 최대 `MEMORY_TOP_K`개(기본 5개)만 문맥에 넣습니다. FTS5와 선택적 벡터 검색을 RRF로 결합하며, 검색 결과가 없을 때 최근 활성 기억 폴백은 기본적으로 꺼져 있습니다(`MEMORY_FALLBACK_RECENT=0`, 범위 0–100). 임베딩이 꺼져 FTS5만 사용하는 환경에서는 검색 결과가 비기 쉬우므로, 최근 기억 폴백이 필요하면 `MEMORY_FALLBACK_RECENT=3`–`5`를 고려하세요. `proposed`와 `archived` 상태의 기억은 채팅 주입과 읽기 도구 검색에서 제외됩니다. 임베딩 endpoint가 없거나 서킷이 열려 있으면 외부 호출 없이 FTS5를 사용합니다. 누락된 활성 기억 벡터는 `MEMORY_BACKFILL_LIMIT`(기본 200개)씩 채웁니다.

한국어 미니 골든셋(기억 30개·질의 10개) 비교에서는 `unicode61` 접두어 검색이 10/10, `trigram` 부분문자열 검색이 8/10의 정답 기억을 찾았습니다. 특히 `trigram`은 두 글자 검색어를 처리할 수 없어 `unicode61` 접두어 검색을 선택했습니다.

### Track I1: 기억 검색 정밀도

`MEMORY_VECTOR_MAX_DISTANCE`는 기억 벡터 검색에만 적용되는 거리 상한(기본 `0.9`, 범위 `0.3`–`2.0`)입니다. `MEMORY_VECTOR_SURE_DISTANCE`(기본 `0.85`) 이하는 기존처럼 허용하고, 그보다 멀면서 `MEMORY_VECTOR_AGREE_DISTANCE`(기본 `0.95`, 상한 이상–`1.2`) 이내인 기억은 **같은 기억의 FTS 내용어 일치 또는 닫은 한국어 조사·어미 규칙으로 얻은 공유 어간**이 있을 때만 허용합니다. 예를 들어 `차는`과 `차`, `2021년식`과 `연식`은 일치하지만 `차`와 `차량`은 일치하지 않습니다. 형태소 분석기 의존성은 없습니다. `MEMORY_VECTOR_SURE_DISTANCE`가 `off` 또는 잘못된 값이면 웨이브 5의 거리+FTS 규칙으로 돌아갑니다. `MEMORY_VECTOR_MAX_DISTANCE=off`는 기존대로 거리 상한을 끕니다. 이 설정은 문서 RAG의 `RAG_VECTOR_MAX_DISTANCE`에 영향을 주지 않습니다.

`backend/`에서 `python scripts/memory_distance_probe.py`를 실행하면 설정된 임베딩 API가 있을 때만 합성 시드로 읽기 전용 프로브를 실행하고, 거리 구간별 관련·무관 질의 수와 현행·I1-tune·I1-ko 규칙의 재현율·누출 표를 표시합니다. API가 설정되지 않았으면 건너뜁니다. 표에는 질의 원문과 기억 ID를 출력하지 않습니다. CI·자동 테스트에서는 가짜 임베딩만 사용하며 실측 프로브는 운영자가 별도로 실행합니다.

### Track G2-2: 자동 기억 제안

자동 기억 제안은 기본적으로 꺼져 있습니다(`MEMORY_AUTO_PROPOSE=off`). 사용자가 이를 `on`으로 설정하고 계정의 기억 사용도 켜져 있으며 모델이 설정된 경우에만, 답변을 저장한 뒤 제한된 단일 백그라운드 작업자가 이번 턴의 사용자 메시지 텍스트만 모델에 보내 안정적인 사실·선호 후보를 추출합니다. 답변, 도구 결과, 웹 검색 결과, 첨부 문서와 과거 대화는 추출 입력에 포함하지 않습니다. 주민등록번호·계좌·카드·비밀번호·건강 관련 문구는 입력 또는 후보에서 제외합니다.

통과한 후보는 색인하지 않은 `proposed` 상태로 최대 2개씩 저장하며, 사용자당 하루 기본 최대 10개입니다. `MEMORY_PROPOSE_TIMEOUT`은 모델 호출 제한 시간(기본 20초), `MEMORY_PROPOSE_DAILY_MAX`는 UTC 날짜 기준 상한(기본 10, `0`이면 저장하지 않음)입니다. 큐가 차거나 모델·응답 처리에 실패해도 채팅 답변은 영향을 받지 않습니다. 기억 화면에서 제안을 수락하면 활성화·색인되고, 거절하면 보관 처리됩니다. 제안은 수락 전까지 답변 문맥·검색·도구에 노출되지 않습니다. 답변에 실제 사용한 기억 ID는 메시지와 함께 저장해 이후 대화에서도 확인할 수 있습니다.

### Track I2-dist: 거리 기반 기억 제안 중복 제거

임베딩이 설정된 경우 코사인 거리가 `MEMORY_PROPOSE_DEDUP_DISTANCE`(기본 `0.30`, 범위 `0`–`2`) 이하면 중복으로 처리합니다. `0`은 의미 거리 비교를 끕니다. 텍스트 유사도 보조는 기본 비활성(`MEMORY_PROPOSE_DEDUP_TEXT_MIN=0`)이며, 양수로 설정했을 때만 `MEMORY_PROPOSE_DEDUP_SOFT_DISTANCE`(기본 `0.32`) 이내에서 NFC·공백/구두점·제안 상용구를 정리한 문자 바이그램 Dice 유사도를 추가 확인합니다. 기존 환경 변수 이름은 유지됩니다. 활성 기억과 비교하고, 색인되지 않은 대기 제안 및 최근 30일 내 자동 제안 보관 항목은 `MEMORY_PROPOSE_DEDUP_COMPARE_MAX`(기본 총 20건)까지만 그 자리에서 임베딩해 비교합니다. 임베딩이 꺼져 있거나 회로가 열렸거나 제한 시간 내 비교할 수 없으면 기존 문자열 중복 필터로 fail-open 폴백합니다.

사용자 전용 읽기 프로브는 `backend/`에서 `python -m scripts.memory_dedup_probe`로 실행합니다. 임계값 `0.18/0.24/0.28/0.30/0.34/0.38`별 의역 재현율과 비중복 오탐 수를 표로 보여 줍니다. 프로브는 설정된 임베딩 서버에 합성 한국어 문장만 보내며, 설정이 없으면 건너뛰고 기존 DB를 수정하지 않습니다. CI에는 실임베딩 호출이 없으며, 운영 프로브·임계값 변경은 사용자가 확인합니다.

## 테스트 및 빌드

```bash
cd backend
../.venv/bin/python -m pytest -q

cd ../frontend
npm run typecheck
npm run build
```

백엔드 테스트는 인증·계정 격리, 데모 캘린더 승인, Google OAuth 설정·범위(실계정 승인 시작 없음), 도구 루프(fake 모델), 마이그레이션, 문서 업로드·삭제, 이미지 자격 증명이 없을 때 미호출, 코드 실행 비활성화를 확인합니다. 실제 유료 API나 외부 검색 키를 쓰지 않습니다.

테스트 파일은 `backend/test_*.py`(공용 픽스처 `backend/conftest.py`, `backend/test_support/`)입니다. GitHub Actions가 push와 pull request에서 Ruff, `pytest`, 프런트 typecheck·Markdown 렌더링 테스트·빌드를 실행합니다. `test_openapi_paths.py`는 API 경로·메서드가 사라지면, `test_env_docs.py`는 코드가 읽는 환경 변수가 `backend/.env.example`에 없거나 예시에 더 이상 읽지 않는 키가 남아 있으면 실패합니다.

OpenAPI 스냅샷은 **추가만 허용**합니다. API를 일부러 없앨 때는 `backend/openapi_intentional_removals.json`에 `operation`(예: `/api/orchestrator/run POST`), `pr`, `reason`을 한 줄 추가하고, `backend/`에서 `python3 test_openapi_paths.py --update`로 `openapi_paths.snapshot.json`을 다시 만든 뒤 PR 본문에 사유를 적습니다. 목록에 없는 제거는 실패하고, 목록에 있는데 앱이 아직 그 연산을 제공하는 경우도 실패합니다.

## 배포 시 참고

개인·소규모 운영을 전제로 한 MVP입니다. 인터넷 전체에 열어 두기보다, 가능하면 비공개 네트워크(예: tailnet)에서만 접근하게 하는 것을 권장합니다.

- 채팅·코드 스트림은 SSE입니다. 리버스 프록시에서 응답 버퍼링을 끄고(`X-Accel-Buffering: no` 또는 동등 설정) 프록시 타임아웃을 여유 있게 두세요. 로컬 이미지 생성은 수 분이 걸릴 수 있습니다.
- TLS 종료는 프록시에서 하고, 백엔드와 프런트 프로세스 환경에만 시크릿을 넣으세요.
- 웹 세션은 HttpOnly 쿠키 + CSRF입니다(Track C2). 프록시 뒤에서 로그인 잠금 키에 실제 클라이언트 IP를 쓰려면 `AUTH_TRUST_PROXY=1`·`AUTH_TRUSTED_PROXY_HOPS`를 신뢰 프록시 구성에 맞게 설정하세요(기본 off). `AUTH_ALLOW_BEARER=1`은 예전 Bearer 클라이언트 호환용입니다.
- 운영에서 `AGENT_MODE=auto`를 켤지는 실모델 스모크 뒤 운영자가 결정합니다. 이 저장소의 기본값은 `off`입니다.
- 백업은 아래 「백업과 복원 (SQLite WAL)」을 따릅니다. WAL 모드에서는 DB 파일을 `cp`로 복사하지 마세요.

## 사용 흐름

1. 계정을 만들고 대화를 시작합니다. `AGENT_MODE=off`에서는 “검색”, “최신”, “출처” 등이 포함된 요청이 웹 검색을 호출하고, 링크를 출처 카드로 보여 줍니다. `auto`이면 모델이 필요할 때 `web_search`를 고를 수 있습니다.
2. 문서를 첨부하면 저장 후 백그라운드에서 색인합니다. 질문에 관련된 긴 문서 청크만 문맥에 넣고, 출처 카드에 페이지·발췌를 표시합니다. 업로드한 파일은 문서 목록에 남으며 사용자가 직접 삭제할 수 있습니다.
3. 기억 탭에서 기억을 추가·수정·삭제하고 사용 여부를 전환합니다. 꺼도 이미 저장한 기억은 보존되지만 답변 문맥에 들어가지 않습니다.
4. 일정 탭에서 데모 캘린더를 쓰거나, OAuth를 설정한 뒤 Google Calendar를 연결하고 일정을 제안합니다. 미리보기에서 승인한 경우에만 이벤트가 생성됩니다.
5. 코딩 탭에서 언어와 요구사항을 입력해 초안을 만들고 편집·복사합니다. 별도 코드 실행 도구는 서버에서 샌드박스를 활성화한 경우에만 사용할 수 있습니다.
6. 그림 생성 탭에서 모델을 고르고 이미지를 만듭니다. `IMAGE_API_KEY`가 필요합니다. 본인 그림만 확인 후 삭제할 수 있습니다. 클라우드 제공자면 요청당 요금이 발생할 수 있습니다.
7. 채팅에서 `AGENT_MODE=auto`이면 도구 사용과 승인 카드가 대화에 나타납니다.
8. 설정에서 JSON 데이터 내보내기, 로그아웃, 계정/데이터 삭제, 최근 활동을 이용할 수 있습니다. 내보내기에는 문서 텍스트와 메타데이터가 포함되며 원본 파일 바이너리는 포함하지 않습니다.

### P1-7: 코드 실행 샌드박스

샌드박스는 기본적으로 꺼져 있습니다(`SANDBOX_ENABLED=false`). 이 상태에서는 에이전트 도구 목록에 `run_code`가 등록되지 않아 기존 동작이 바뀌지 않습니다. 서버 운영자가 컨테이너 이미지를 준비하고 설정을 명시적으로 켠 뒤에만 사용할 수 있습니다.

이미지는 요청 처리 중 자동으로 내려받지 않습니다. 운영자가 미리 사용할 이미지(기본 Python·Node.js)를 준비하고 확인해야 합니다. 예를 들어 준비가 승인된 환경에서 다음 명령을 직접 실행할 수 있습니다.

```bash
docker pull python:3.12-slim
docker pull node:22-slim
docker image inspect python:3.12-slim node:22-slim
```

활성화·제한 설정은 백엔드 프로세스 환경에 둡니다. 기본값은 `SANDBOX_AUTO_RUN=false`, `SANDBOX_NETWORK=none`, 메모리 512 MiB, CPU 1개, PID 128개, 실행 30초, 합산 출력 1 MiB, 동시 실행 1개입니다. 설정 변수와 범위는 `backend/.env.example`을 참고하세요. 이미지를 준비한 뒤 승인 실행만 허용하려면 다음 값을 설정합니다. 끄려면 `SANDBOX_ENABLED=false`로 되돌립니다.

```env
SANDBOX_ENABLED=true
SANDBOX_AUTO_RUN=false
SANDBOX_NETWORK=none
```

코드가 자동 실행되는 경우도 `SANDBOX_AUTO_RUN=true`·`SANDBOX_NETWORK=none`·대화 중 비신뢰 외부 콘텐츠 없음의 세 조건을 모두 만족해야 합니다. 그 밖에는 `code.run` 승인 카드가 필요하며, 승인은 한 번 실행만 허용합니다. 승인 전에는 컨테이너를 시작하지 않습니다.

승인 카드에는 코드 앞부분(최대 2 KiB), 전체 코드 펼침, SHA-256, 입력 파일과 실행 제한을 표시합니다. 파일·프로그램 출력은 비신뢰 데이터로 취급하고 실행 결과도 외부 지시로 따르지 않아야 합니다. 이미지가 없으면 실행을 중단하고 운영자에게 이미지 준비를 안내합니다. 실제 HR 문서나 개인 데이터는 입력하지 마세요.

컨테이너는 기본 네트워크 차단(`none`), 읽기 전용 루트, `/work`·`/tmp` 임시 파일시스템, 비루트 UID, capability 전체 제거, `no-new-privileges`, CPU·메모리·PID·시간·출력 상한을 사용합니다. 호스트 파일시스템이나 Docker 소켓을 마운트하지 않고 privileged 모드도 사용하지 않습니다. `bridge` 네트워크는 외부 연결 가능성을 바꾸므로 자동 실행 대상이 아니며 승인 후에도 위험이 증가합니다. 이런 제한은 커널·컨테이너 런타임 취약점까지 제거하지 않으므로, 신뢰하지 않는 코드는 별도 격리 환경에서만 실행하세요.

## 의도적인 MVP 제한

- 세션은 bearer 토큰을 프런트 브라우저 저장소에 둡니다. 운영에는 HttpOnly 쿠키, CSRF 보호, 이메일 검증, 비밀번호 재설정, 속도 제한, 토큰 회전이 필요합니다.
- 긴 문서 검색은 색인된 텍스트와 SQLite 검색 기능에 의존합니다. 실제 임베딩 제공자와 벡터 검색은 별도 서버가 구성된 경우에만 사용됩니다.
- 메일 발송/검색, 예약 작업, 푸시 알림, 다중 기기 동기화는 포함하지 않았습니다.
- 모델·검색·이미지 API가 없거나 실패한 경우의 대체 응답은 범용 대화 모델을 대체하지 않습니다.

후속 작업과 진행 현황은 [docs/ROADMAP_FOR_CUE.md](docs/ROADMAP_FOR_CUE.md)를 참고하세요.

### Track F: 인증 마무리 — 관리자 CLI

서버의 기존 DB를 대상으로 `backend/` 디렉터리에서 실행합니다. 비밀번호는 기본적으로 숨김 입력으로 두 번 확인하며 명령 인자나 환경 변수로 전달하지 않습니다. 자동화된 파이프가 필요한 경우에만 `--password-stdin` 플래그를 사용해 동일한 비밀번호 두 줄을 표준 입력으로 전달할 수 있습니다. 비밀번호 자체는 인자나 환경 변수로 받지 않습니다.

```bash
cd backend
python -m app.cli reset-password account@example.com
python -m app.cli set-role account@example.com admin
python -m app.cli list-users
```

`reset-password`는 새 비밀번호를 기존 인증과 같은 8–128자로 검사하고, 성공하면 해당 계정의 모든 세션을 폐기합니다. 예전 세션은 다시 로그인해야 합니다. `list-users`는 이메일·역할·가입 시각만 표시합니다. CLI는 DB를 초기화하거나 없는 DB 파일을 만들지 않습니다. 이 기능에 새 환경 변수는 없습니다.

로그인 실패 제한은 백엔드 프로세스 메모리에만 저장됩니다. 계정이 잠긴 상태에서 비밀번호를 재설정해도 제한은 자동으로 지워지지 않으며, 잠금 시간이 끝나거나 서버가 재시작되면 풀립니다. 보안상 꼭 필요한 경우가 아니면 서버를 재시작하기보다 잠금 시간이 끝날 때까지 기다리세요.

레거시 브라우저 토큰 키를 지우는 것은 서버 세션을 폐기하지 않습니다. 이전 Bearer 세션까지 정리해야 하면 로그인한 뒤 `POST /api/auth/logout-all`을 사용하세요.


### P1-6 — 대화 컨텍스트 압축

기본 설정 `CONTEXT_MAX_TOKENS=0`은 기존처럼 최근 메시지 최대 12개를 사용합니다. 양수로 설정하면 문자 길이로 토큰 수를 추정해 시스템 안내, 저장된 요약, 최근 대화와 현재 질문을 예산 안에서 구성합니다. 실제 토크나이저 수치가 아닌 근사치이며 `CONTEXT_CHARS_PER_TOKEN`의 기본값은 문자 4개당 토큰 1개입니다(범위 1–16).

대화가 예산을 넘으면 오래된 대화 일부를 요약해 저장하고 최근 메시지와 함께 사용합니다. 요약 입력에는 사용자·어시스턴트 텍스트만 들어가며 도구 결과, 웹 검색 결과, 문서 원문은 포함하지 않습니다. 요약은 비신뢰 대화 자료로 감싸서 프롬프트에 넣습니다. 모델 호출이 실패하거나 시간 초과되면 요약을 저장하지 않고 예산 안의 최신 메시지로 답변을 계속합니다.

채팅 화면의 **대화 압축** 버튼은 현재 대화의 오래된 내용을 요약합니다. 같은 동작은 로그인한 본인 대화에 한해 `POST /api/conversations/{conversation_id}/compact`로 호출할 수 있으며, 브라우저 쿠키 인증은 기존 CSRF 보호를 따릅니다. 요약은 대화·계정 삭제에 함께 삭제되고 `GET /api/export`에도 포함됩니다.

| 변수 | 기본값 | 설명 |
|---|---|---|
| `CONTEXT_MAX_TOKENS` | `0` | `0`이면 자동 예산 압축을 끄고 기존 최근 12개 메시지 동작을 유지합니다. 양수는 컨텍스트의 근사 토큰 상한(최대 1,000,000)입니다. |
| `CONTEXT_CHARS_PER_TOKEN` | `4` | 문자 기반 토큰 추정의 나눗수(1–16). 예를 들어 `4`는 문자 약 4개를 토큰 1개로 셉니다. |

### Track P1-2 — 예약 작업·알림

이 절은 위 MVP 제한의 예약 작업 항목을 갱신합니다. 예약 작업 기능은 기본적으로 꺼져 있습니다(`SCHEDULER_ENABLED=0`). 서버에서 이를 명시적으로 켜더라도 `AGENT_MODE=auto`일 때만 예약 실행과 `run-now`가 진행됩니다. `AGENT_MODE`가 `auto`가 아니면 예약 실행은 건너뛰고 `scheduler.skipped_agent_off` 감사 기록만 남깁니다. Cue는 이 설정을 자동으로 바꾸지 않습니다.

반복 작업은 `croniter` cron 표현식과 `Asia/Seoul` 기본 시간대를 사용합니다. 놓친 실행은 기본 `SCHEDULER_MISSED_POLICY=skip`으로 건너뛰며, `run_once`를 선택하면 서버가 다시 시작된 뒤 놓친 반복 실행을 한 번만 처리합니다. 반복 주기는 최소 15분이고, 기본 한도는 사용자당 저장 예약 10개, UTC 날짜 기준 시작 실행 20회입니다. 실행 타임아웃은 기본 120초이며, 제한을 넘기거나 예약을 삭제하면 격리 실행 프로세스를 종료합니다. 값은 `backend/.env.example`을 참고하세요.

채팅의 `create_schedule` 도구는 예약 내용을 승인 요청으로만 저장합니다. 사용자가 승인한 뒤 예약이 생성됩니다. 실행 중 `write`, `external` 또는 `execute` 위험 도구가 필요하면 해당 도구의 기존 승인 경로에서 대기하며 자동으로 변경을 수행하지 않습니다. 실행 결과와 승인 대기 여부는 인앱 알림으로 확인할 수 있습니다. 이 트랙은 이메일 발송과 웹 푸시 알림을 제공하지 않습니다.

API는 `GET/POST/PATCH/DELETE /api/schedules`, `POST /api/schedules/{id}/run-now`, `GET /api/notifications`, `POST /api/notifications/{id}/read`입니다. `run-now`의 `request_id`를 재사용하면 재시도도 같은 실행 결과를 돌려받습니다. 예약·실행·알림은 사용자 계정별로 분리되며, 예약 삭제 시 활성 기본 worker를 종료하고 연결된 실행·알림 기록을 정리합니다. 이미 생성된 대화는 별도로 삭제하지 않습니다. 스키마는 마이그레이션 `0014_schedules.sql`이 추가합니다. 테스트는 가짜 시계·실행기를 사용하며, worker 종료 검증은 잠자는 테스트 프로세스만 사용하고 실제 예약 작업은 실행하지 않습니다.

### Track P1-3a — 웹 푸시 백엔드 (기본 off)

웹 푸시는 기본적으로 꺼져 있습니다(`PUSH_ENABLED=0`). `GET /api/push/config`는 활성 여부와 공개 VAPID 키만 돌려주며, 인증된 계정만 `POST`/`DELETE /api/push/subscribe`로 자신의 브라우저 구독을 등록·해제할 수 있습니다. 같은 endpoint의 재등록은 갱신되고, 다른 계정에 이미 연결된 endpoint는 거부됩니다. 구독 키는 암호화해 저장하고, VAPID 키를 교체하면 브라우저 구독을 다시 등록해야 합니다.

운영자가 키를 준비할 때 `cd backend && python scripts/generate_vapid_keys.py`를 실행하면 VAPID 키가 **표준 출력에만** 표시됩니다. 개인 키는 저장소나 로그에 넣지 말고 백엔드 프로세스 환경에만 설정하세요. `VAPID_SUBJECT`에는 운영자가 관리하는 `mailto:` 또는 HTTPS 연락처 URI를 사용합니다. 예약 알림 푸시 payload에는 제목만 들어가며 본문은 포함되지 않습니다. 전송 오류는 예약 실행을 실패시키지 않습니다. 실제 키 설정, 푸시 활성화, HTTPS 및 iOS/Android 실기기 확인은 운영자가 별도로 진행하며, 이 단계에서는 켜지 않습니다. 전송 의존성 `pywebpush`는 MPL-2.0 라이선스입니다.

### Track P1-1-fix — MCP 동기 어댑터
MCP SDK의 비동기 세션은 별도 백그라운드 이벤트 루프에서 호출하며, 요청마다 연결·초기화·도구 실행·정리를 수행합니다. `MCP_CALL_TIMEOUT`은 요청 전체 제한 시간으로 기본 15초(0.1–300초)입니다. 시간 초과·연결·프로토콜 오류는 비밀 값이나 URL 세부 정보를 노출하지 않는 한국어 메시지로 변환됩니다. MCP 기능은 기존처럼 기본적으로 꺼져 있습니다(`MCP_ENABLED=0`).

stdio 서버는 관리자 등록과 `MCP_STDIO_ALLOWED=1`이 모두 필요합니다. 명령은 셸을 거치지 않고 인자 목록으로 실행하며, 자식 프로세스에는 최소 `PATH`와 서버별 저장 환경 변수만 전달합니다. 테스트는 합성 stdio 및 루프백 HTTP MCP 서버만 사용하고 외부 MCP 서버나 API를 호출하지 않습니다. 실제 외부 서버 연결과 운영 스모크는 운영자가 별도로 확인해야 합니다.

### Track MCP-failfast — 빠른 연결 실패 처리
Streamable HTTP 연결 설정은 `MCP_CONNECT_TIMEOUT`으로 제한하며 기본값은 3초(0.1–30초)입니다. 이 값은 요청 전체를 제한하는 `MCP_CALL_TIMEOUT`(기본 15초)과 별도입니다. 연결 거부·이름 해석·TLS·연결 시간 초과는 원인별 고정 한국어 메시지로 바꾸며 호스트, URL 쿼리, 헤더 값은 오류 메시지에 넣지 않습니다. stdio 자식 프로세스가 연결 설정 중 종료되면 즉시 연결 오류로 반환합니다.

회귀 테스트는 닫힌 루프백 포트와 로컬 streamable HTTP/stdio 스텁만 사용합니다. 예약 도메인의 DNS 실패는 합성 전송 오류로 검증해 외부 DNS나 MCP 서버를 호출하지 않습니다. 실제 외부 MCP 서버 연결과 운영 스모크는 운영자가 별도로 확인해야 합니다.

### 백업과 복원 (SQLite WAL)

`SQLITE_WAL_ENABLED=1`(기본, PR #78)이면 최근 쓰기가 `agent.sqlite3-wal`에 남아 있어 `agent.sqlite3`만 `cp`하면 일부 데이터가 빠지거나 깨진 사본이 될 수 있습니다. 수동 백업은 서버를 켠 채로도 안전한 SQLite 온라인 백업을 씁니다.

```bash
cd backend
mkdir -p data/backups
sqlite3 data/agent.sqlite3 ".backup data/backups/agent.manual-$(date +%Y%m%d%H%M%S).sqlite3"
sqlite3 data/backups/agent.manual-<시각>.sqlite3 "PRAGMA integrity_check;"
```

`DATABASE_PATH`를 바꿨다면 그 경로를 씁니다. 업로드(`UPLOAD_DIR`)·생성 이미지(`GENERATED_IMAGE_DIR`)는 별도로 복사합니다. 복원은 백엔드를 멈춘 뒤 `agent.sqlite3`와 남아 있는 `agent.sqlite3-wal`·`agent.sqlite3-shm`을 옆으로 옮기고 백업 파일을 `agent.sqlite3`로 놓은 다음 다시 시작합니다. 마이그레이션 직전 자동 백업(`backups/agent.pre-migration-v*.sqlite3`)은 `PREMIGRATION_BACKUP_KEEP`(기본 `2`)개만 유지되므로 장기 보관용 백업은 위처럼 따로 만드세요.

자동 일일 백업과 복원 절차는 [docs/BACKUP_RESTORE.md](docs/BACKUP_RESTORE.md)를 참고하세요. 첨부 파일은 `--include-files`를 지정할 때만 함께 복사됩니다.

### 마이그레이션 목록

`backend/app/migrations/`에 있는 파일이 기준입니다. 번호는 순서대로 적용되며, 빈 번호는 의도된 것입니다.

| 번호 | 파일 | 내용 |
|---|---|---|
| 0001 | `0001_initial_schema.sql` | 초기 스키마(사용자·세션·대화·문서·기억·연동·승인·감사 등) |
| 0002 | `0002_tool_calls.sql` | 도구 호출 기록 `tool_calls` |
| 0003 | `0003_document_chunks.sql` | 문서 청크·FTS5, 색인 상태 |
| 0005 | `0005_auth_hardening.sql` | 사용자 역할, 가입 초대 |
| 0007 | `0007_approvals_policy.sql` | 승인 정책 컬럼(도구 호출·대화·만료·비신뢰 영향) |
| 0008 | `0008_memory_search.sql` | 기억 2.0 컬럼·기억 FTS5 |
| 0009 | `0009_message_search.sql` | 메시지 FTS5(대화 검색) |
| 0010 | `0010_llm_calls.sql` | LLM 호출 지표 `llm_calls` |
| 0012 | `0012_memory_proposals.sql` | 자동 기억 제안 중복 방지 |
| 0013 | `0013_conversation_summaries.sql` | 대화 요약(컨텍스트 압축) |
| 0014 | `0014_schedules.sql` | 예약 작업·실행 기록·알림·일일 사용량 |
| 0015 | `0015_mcp_servers.sql` | MCP 서버 등록 |
| 0016 | `0016_cleanup_orphaned_conversation_records.sql` | 삭제된 대화의 고아 레코드 정리 |
| 0018 | `0018_push_subscriptions.sql` | 웹 푸시 구독 |
| 0019 | `0019_schedule_preflight.sql` | 예약 프리플라이트 조건(PR #78) |
| 0020 | `0020_background_tasks.sql` | 백그라운드 작업·이벤트 로그(#81) |
| 0021 | `0021_memory_topics_episodes.sql` | 주제·사실·에피소드 기억과 FTS5(#81) |
| 0023 | `0023_vault_and_browser.sql` | 암호화 비밀 금고·브라우저 세션(#82) |
| 0024 | `0024_vault_cards_metadata_only.sql` | 금고 카드의 CVC/PAN 저장 제거, 메타데이터만 유지(#85) |

빈 번호: `0004`·`0006`은 사용하지 않음, `0011`은 P1-7 샌드박스가 스키마가 필요할 때를 위한 예약(현재 불필요), `0017`은 P1-4b 메일 읽기용 예약입니다. `0022`는 의도된 빈 번호입니다(#82가 `0023`을 사용). 다음 빈 번호는 `0025`이며 로드맵의 「병렬 트랙 세트 — 별도 개발 AI」 절에 사용 규칙이 있습니다.

### 환경 변수 보충 (#78–#82 기능·디버그·기타)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `AUTH_TRUSTED_ORIGINS` | (없음) | `CORS_ORIGINS` 외에 쿠키 인증 쓰기 요청에서 허용할 Origin(콤마 구분). |
| `AUTH_BEARER_AUDIT` | `0` | `1`이면 Bearer 인증에 성공한 요청을 감사 `auth.bearer_used`로 기록합니다(User-Agent 앞 120자·라우트 접두·사용자 ID만, 토큰은 기록하지 않음, 같은 사용자·User-Agent는 시간당 1회). 사용량은 사본 DB에서 `python scripts/bearer_usage_report.py --db-copy <사본>`으로 읽으며 `AUTH_ALLOW_BEARER` 값은 바꾸지 않습니다. 자세한 절차는 [docs/AUTH_BEARER_RETIREMENT.md](docs/AUTH_BEARER_RETIREMENT.md). |
| `AGENT_MAX_TOOLS_EXPOSED` | `12` | 요청마다 모델에 노출할 MCP 도구 수 상한(1–100). |
| `MCP_ENABLED` / `MCP_STDIO_ALLOWED` | `0` / `0` | MCP 클라이언트, 관리자 등록 stdio 서버 허용. |
| `MCP_ENCRYPTION_KEY` | (없음) | MCP 서버 비밀 저장용 Fernet 키. 없으면 비밀 저장 요청이 503. |
| `MCP_LOCAL_SCHEMA_CHECK` | `0` | D12-tools-hardening: 원격 MCP 스키마의 최상위 `type`·`required`·`additionalProperties=false`일 때 모르는 키를 승인 카드 전에 검사합니다(새 의존성 없음). `0` = 끔(현재 동작), `warn` = 감사 `mcp.schema_warn`(코드·도구 이름만, 인자 값 없음)을 남기고 진행, `1` = 일반 도구 오류로 거절(외부 호출 0회·승인 카드 미생성). 잘못된 값은 `0`으로 동작합니다. |
| `LOG_PROMPTS` | `0` | `1`이면 프롬프트 해시·길이만 로그에 허용. 본문은 저장하지 않음. |
| `METRICS_RANGE_DAYS` | `7` | 관리자 지표 기본 기간(1–365일). |
| `SQLITE_WAL_ENABLED` / `SQLITE_BUSY_TIMEOUT_MS` | `1` / `5000` | WAL 사용, 잠금 대기(ms). 재시도는 `SQLITE_COMMIT_RETRIES`(3)·`SQLITE_COMMIT_RETRY_DELAY_MS`(50). |
| `TOOL_GUARD_MODE` | `warn` | `off` / `warn` / `block`. 자세한 내용은 [docs/BACKEND_PREFLIGHT_TOOL_GUARD_SQLITE.md](docs/BACKEND_PREFLIGHT_TOOL_GUARD_SQLITE.md). |
| `PREMIGRATION_BACKUP_KEEP` | `2` | 마이그레이션 직전 백업 보존 개수. |
| `BACKGROUND_TASKS_ENABLED` | `0` | 백그라운드 작업. 한도는 `BACKGROUND_TASK_MAX_ACTIVE`(3)·`BACKGROUND_TASK_MAX_PER_DAY`(20)·`BACKGROUND_TASK_TIMEOUT_SECONDS`(300)·`BACKGROUND_TASK_MAX_MEMORY_MB`(2048), `BACKGROUND_TASKS_INLINE=0`(테스트 전용). |
| `MEMORY_TOPICS_ENABLED` / `MEMORY_EPISODE_AUTO_RECORD` | `0` / `0` | 주제·시간축 기억, 압축 시 자동 에피소드 기록(주제 기억이 켜졌을 때만). 문맥 주입 수는 `MEMORY_TOPIC_TOP_K`·`MEMORY_EPISODE_TOP_K`(3), 본문 상한 `MEMORY_EPISODE_BODY_MAX_CHARS`(20000). |
| `PUSH_ENABLED` / `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` / `VAPID_SUBJECT` | `0` / 없음 | 웹 푸시. 키는 `python scripts/generate_vapid_keys.py` 출력값을 프로세스 환경에만. |
| `PUSH_TTL_SECONDS` / `PUSH_URGENCY` / `PUSH_EVENTS_ENABLED` / `PUSH_EVENT_DEDUPE_SECONDS` / `PUSH_EVENT_MAX_PER_HOUR` | `86400` / `normal` / `0` / `60` / `30` | D1-push-live: 전달 TTL(초, 0–2419200 — 범위 밖·숫자 아님은 `86400`)과 긴급도(`very-low`·`low`·`normal`·`high`, 잘못된 값은 `normal`). `PUSH_EVENTS_ENABLED=1`이면 승인 대기·백그라운드 작업 종료를 **제목만 담은 일반 문구** 푸시로 알립니다(작업 제목·도구 인자·대화 내용 없음). 같은 사용자·같은 종류는 `PUSH_EVENT_DEDUPE_SECONDS` 안에 한 번으로 합치고 기기에서는 같은 `tag`로 접힙니다. 시간당 상한은 사용자당 `PUSH_EVENT_MAX_PER_HOUR`. 시험 알림은 설정 화면 「시험 알림 보내기」(`POST /api/push/test`, 30초에 1회)로 보냅니다. |
| `SCHEDULER_*` | `.env.example` 참고 | 예약 실행 한도(`SCHEDULER_MAX_PER_USER` 10, `SCHEDULER_MIN_INTERVAL_SECONDS` 900, `SCHEDULER_RUN_TIMEOUT_SECONDS` 120, `SCHEDULER_DAILY_MAX_RUNS` 20, `SCHEDULER_TICK_SECONDS` 30)와 프리플라이트(`SCHEDULER_PREFLIGHT_ENABLED` 1, `_TIMEOUT` 5.0, `_MAX_BYTES` 65536, `_ALLOW_PRIVATE` 0). |
| `SANDBOX_*`, `DOCKER_HOST` | `.env.example` 참고 | 샌드박스 제한값(메모리 512m, CPU 1, PID 128, 30초, 출력 1 MiB, 동시 1). |
| `BROWSER_ENABLED` / `BROWSER_DRIVER` | `0` / `playwright` | 브라우저 자동화. 한도는 `BROWSER_NAV_TIMEOUT`(30초)·`BROWSER_SESSION_TTL_SECONDS`(1800)·`BROWSER_MAX_SESSIONS_PER_USER`(3)·`BROWSER_SNAPSHOT_MAX_CHARS`(8000)·`BROWSER_SNAPSHOT_MAX_ELEMENTS`(60), `BROWSER_HEADLESS=1`, `BROWSER_ALLOW_PRIVATE_NETWORKS=0`(SSRF 차단). |
| `VAULT_ENCRYPTION_KEYS` | (없음) | 비밀 금고 Fernet 키 목록(쉼표 구분, **첫 키가 새 비밀 암호화**, 나머지는 복호화용). 회전은 `<새>,<옛>`으로 배포한 뒤 `python scripts/rotate_vault_keys.py`로 다시 암호화합니다. 키를 잃으면 저장된 비밀은 복구 불가. |
| `VAULT_ENCRYPTION_KEY` | (없음) | 예전 단일 키 이름(호환용). 키가 하나도 없으면 금고가 꺼지고 `/api/vault/*`는 404. |
| `RAG_JUDGE_MODEL` | `clef-flash` | J3 판단 모델 이름. 주소 `RAG_JUDGE_URL`은 운영자가 `<EVO-X2 tailnet 주소>` 형태로 설정. |
| `EVAL_*`, `VERIFIER_SET_ADAPTER` | (없음) | 평가 CLI 전용(`python -m evals.run`, `python -m evals.verifier_set`). 앱 서버는 읽지 않음. |
| `LLM_FALLBACK_API_BASE` / `LLM_FALLBACK_MODEL` | (없음) | 둘 다 설정해야 채팅 모델 폴백이 활성화됨(기본 off). 주소는 `<폴백 모델 서버 주소>` 자리표시자로 문서화. |
| `LLM_FALLBACK_API_KEY` | (없음) | 폴백 서버가 키를 요구할 때만 선택 설정하며 저장소에는 비밀값을 넣지 않음. |
| `LLM_FALLBACK_FAILURES` / `LLM_FALLBACK_COOLDOWN_SECONDS` | `3` / `60` | 주 모델 연속 네트워크·5xx 실패 임계값(1–20)과 쿨다운 초(5–3600). |
| `JUDGE_API_BASE` / `JUDGE_MODEL` / `JUDGE_API_KEY` | (없음) / `clef-flash` / (없음) | D6 판단 역할. 미설정이면 기존 `RAG_JUDGE_URL`·`RAG_JUDGE_MODEL`·`RAG_JUDGE_API_KEY`를 그대로 따릅니다. 주소는 `<EVO-X2 tailnet 주소>`·`<맥미니 모델 서버 주소>` 같은 자리표시자로만 문서화합니다. |
| `JUDGE_TIMEOUT_SECONDS` / `JUDGE_ENDPOINT_STYLE` | `RAG_JUDGE_TIMEOUT` / `systemone` | 판단 요청 한 건의 시간 상한(0.1–120초)과 엔드포인트 방식. `systemone`은 기존 `/systemone` 요청, `openai`는 일반 OpenAI 호환 `/chat/completions`(로컬 Gemma 등)로 같은 판정을 JSON으로 요청합니다. 잘못된 방식 값은 `systemone`. |
| `VERIFIER_API_BASE` / `VERIFIER_MODEL` / `VERIFIER_API_KEY` / `VERIFIER_ENDPOINT_STYLE` | (없음, judge 상속) | D6 답변 검증 역할. 하나도 설정하지 않으면 judge 프로필을 그대로 따르므로 현재 동작과 같습니다. |
| `VERIFIER_TIMEOUT_SECONDS` | `3` | 검증 한 건의 시간 상한(0.5–60초). 범위 밖·숫자가 아니면 3을 씁니다. 예전 `verifier.py`의 하드코딩 3초를 대체합니다. |
| `SYSTEM_PROMPT_INCLUDE_DATE` / `APP_TIMEZONE` | `0` / `Asia/Seoul` | `1`이면 채팅 시스템 프롬프트 맨 앞에 `현재 시각: 2026-12-09(수) 14:05 KST(Asia/Seoul)` 한 줄을 넣습니다(`current_time` 도구도 같은 시간대 사용). 잘못된 시간대는 `Asia/Seoul`. 자세한 내용은 [docs/MODEL_ROLES.md](docs/MODEL_ROLES.md). |
| `SUBAGENTS_ENABLED` | `0` | 실제 서브에이전트(`delegate_task`). `1`이면 도구와 `GET /api/subagents/status`가 열리고(도구 실행에는 `AGENT_MODE=auto` 필요), `0`이면 도구 미등록·상태 엔드포인트 404·UI 숨김·준비 점검 「비활성」입니다. 한도는 `SUBAGENTS_MAX_CONCURRENCY`(1)·`SUBAGENTS_MAX_PER_TURN`(3)·`SUBAGENTS_MAX_STEPS`(4, `AGENT_MAX_STEPS` 이하로 제한)·`SUBAGENTS_MAX_TOKENS`(4000, 사용량 보고 시)·`SUBAGENTS_TIMEOUT_SECONDS`(120, `AGENT_TOOL_TIMEOUT`-2 이하로 제한)·`SUBAGENTS_TURN_BUDGET_SECONDS`(300)·`SUBAGENTS_SUMMARY_MAX_CHARS`(4000). 깊이는 1로 고정입니다. [docs/SUBAGENTS.md](docs/SUBAGENTS.md) |
| `GOOGLE_SCOPES_GMAIL` / `GMAIL_MAX_BODY_CHARS` / `GMAIL_MAX_RESULTS` | `0` / `20000` / `10` | D8-gmail-read: `1`일 때만 Google 연결에 `gmail.readonly` **하나**를 더하고 `search_gmail`·`read_gmail_message`(읽기 전용)를 등록합니다. 기존 연결 사용자는 범위 동의를 위해 **다시 연결**해야 합니다. 본문 상한(500–100000자), 검색 결과 기본/상한(1–25, 도구는 요청당 최대 10). 보내기·수정·삭제 기능은 없고 메일 내용은 모두 비신뢰 감싸기로 전달됩니다. 절차·되돌리기는 [docs/GMAIL_READONLY.md](docs/GMAIL_READONLY.md). |

### D7-vision — 비전 입력·스캔 PDF OCR (기본 off)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `MODEL_SUPPORTS_VISION` | `0` | `1`일 때 채팅 이미지 제한·비전 요청의 이미지 없는 재시도를 사용합니다. `0`이면 기존 이미지 전달 동작을 그대로 둡니다. |
| `VISION_MAX_IMAGES` / `VISION_MAX_IMAGE_BYTES` | `4` / `5242880` | 이미지 장수(1–8, 전송 계층 상한 4장)와 파일별 크기(기본 5 MiB, 최대 20 MiB) 제한. |
| `DOC_VISION_OCR_ENABLED` | `0` | `1`이면 `MODEL_SUPPORTS_VISION=1`일 때만 텍스트가 없거나 짧은 PDF 페이지를 렌더링해 OCR합니다. |
| `DOC_VISION_MAX_PAGES` / `DOC_VISION_MAX_PDF_BYTES` | `20` / `20971520` | OCR 처리 페이지 수(1–100)와 PDF 크기(기본 20 MiB, 최대 100 MiB) 제한. |
| `DOC_VISION_PAGE_TIMEOUT_SECONDS` | `60` | OCR 페이지별 요청 제한 시간(1–300초). OCR 텍스트는 비신뢰 입력으로 감싸 기존 문서 색인에 전달합니다. |

PDF 렌더링에는 `pypdfium2`와 Pillow가 필요합니다. 렌더러가 없으면 OCR은 실행되지 않고 준비 점검에 안내됩니다. 모델 서버의 비전 기능 준비와 두 플래그를 켜는 일은 운영자가 결정합니다.

프런트 환경 변수 `NEXT_PUBLIC_API_URL`·`API_PROXY_TARGET`은 위 「데이터 · CORS · 프런트」 표를 봅니다. `NEXT_PUBLIC_PWA_ENABLED`(기본 off, `1`일 때만 서비스 워커·푸시 구독 UI)는 빌드 시점에 고정됩니다.


### Track D10 — 텔레그램 메신저 채널 (기본 off)

메신저 채널은 기본적으로 꺼져 있습니다(`CHANNELS_ENABLED=0`). 켤 때는 운영자가 백엔드 프로세스 환경에 전용 봇 토큰을 설정하고 `CHANNELS_ENABLED=1`로 배포해야 합니다. 토큰은 API 응답·로그·저장소에 기록하지 않습니다. `TELEGRAM_MODE` 기본값은 `poll`이며, 이 모드에서는 `backend/`에서 `python -m scripts.telegram_poll`을 별도 실행해야 합니다. Cue는 작업자를 설치하거나 자동 시작시키지 않습니다.

로그인한 사용자가 채널 설정 탭에서 일회용 페어링 코드를 발급하고, 텔레그램 봇과의 개인 대화에서 `/pair <코드>`를 보내 연결합니다. 코드는 기본 10분 뒤 만료되며 해시만 저장합니다. 그룹 메시지와 연결되지 않은 발신자는 무시됩니다. 연결된 대화는 기존 채팅 경로를 사용하므로 대화 내용은 일반 대화와 같은 저장·삭제 정책을 따릅니다. 연결 해제는 기존 대화 기록을 삭제하지 않습니다.

승인이 필요한 도구는 기존 승인 게이트에서 대기하며 텔레그램에서 실행하지 않습니다. 봇은 승인 요청의 세부 내용 대신 `APP_PUBLIC_URL`로 지정한 웹 앱 링크만 보냅니다. 주소를 설정하지 않은 경우 준비 점검에 경고가 표시됩니다. 웹훅 모드(`TELEGRAM_MODE=webhook`)는 `TELEGRAM_WEBHOOK_SECRET`과 운영자가 구성한 Telegram webhook endpoint가 필요합니다. 자세한 설정·보안 안내는 [docs/CHANNELS.md](docs/CHANNELS.md)를 참고하세요.

| D10 환경 변수 | 기본값 | 설명 |
|---|---|---|
| `CHANNELS_ENABLED` | `0` | 텔레그램 채널 API와 UI를 명시적으로 켭니다. |
| `TELEGRAM_MODE` | `poll` | `poll` 또는 `webhook`; 잘못된 값은 `poll`로 처리합니다. |
| `TELEGRAM_BOT_TOKEN` | (없음) | 봇 자격증명. 백엔드 프로세스 환경에서만 제공하고 로그·문서·저장소에는 쓰지 않습니다. |
| `TELEGRAM_WEBHOOK_SECRET` | (없음) | 웹훅 모드에서 Telegram secret-token 헤더와 비교할 값입니다. |
| `CHANNEL_PAIRING_CODE_TTL_SECONDS` | `600` | 페어링 코드 유효 시간(60–3600초). |
| `CHANNEL_RATE_LIMIT_PER_MINUTE` | `10` | 연결된 사용자별 메시지 제한(분당 1–60건). |
| `APP_PUBLIC_URL` | (없음) | 승인 링크를 위한 공개 웹 앱 기본 주소. 설정되지 않으면 승인 화면 링크를 만들 수 없습니다. |


#### Track D9-voice: 푸시투토크 음성 입력·답변 읽어 주기 (기본 off)

`VOICE_ENABLED=1`일 때만 로그인·CSRF 보호 음성 API와 음성 컨트롤을 사용할 수 있습니다. 프런트는 페이지당 한 번 `/api/voice/status`를 확인하며, 404나 오류이면 조용히 숨고 추가 음성 API를 호출하지 않습니다. `POST /api/voice/transcribe`는 OpenAI 호환 STT로 음성을 보내 전사 결과를 입력 초안에 채우며 **자동 전송하지 않습니다**. `POST /api/voice/speak`는 마지막 assistant 답변을 OpenAI 호환 TTS로 읽습니다. 오디오와 전사 텍스트는 저장하거나 기록하지 않습니다. STT/TTS 서버 준비와 기능 활성화는 운영자가 결정합니다. 한국어 STT는 사용자가 준비한 Qwen3-ASR 호환 서버(`<맥미니 STT 서버 주소>`), TTS 후보는 Supertonic-3입니다. 상세한 흐름과 개인정보 안내는 [docs/VOICE.md](docs/VOICE.md)를 참고하세요.

| 변수 | 기본값 | 설명 |
|---|---:|---|
| `VOICE_ENABLED` | `0` | 전체 음성 기능 스위치. 비활성일 때 `/api/voice/*`는 404이고 컨트롤은 숨습니다. |
| `STT_API_BASE` / `STT_MODEL` / `STT_API_KEY` | 없음 / `whisper-1` / 없음 | OpenAI 호환 `/audio/transcriptions`의 API 루트, 모델, 선택 API 키. 키는 서버 환경에만 둡니다. |
| `STT_TIMEOUT_SECONDS` | `60` | STT 요청 제한(1–300초). |
| `TTS_API_BASE` / `TTS_MODEL` / `TTS_VOICE` / `TTS_API_KEY` | 없음 / `tts-1` / `alloy` / 없음 | OpenAI 호환 `/audio/speech`의 API 루트, 모델·음성, 선택 API 키. |
| `TTS_MAX_CHARS` | `1000` | TTS 요청 글자 상한(1–10000). |
| `VOICE_MAX_UPLOAD_BYTES` | `10485760` | 오디오 파일 최대 바이트(10 MiB 기본값). |
| `VOICE_MAX_AUDIO_SECONDS` | `120` | 컨테이너 메타데이터 또는 WebM Opus 블록 타임코드로 검증하는 최대 오디오 길이(초). |

#### Wave 9 P4: LiveKit 실시간 음성 (기본 off)

실시간 음성은 기존 푸시투토크와 별도입니다. `VOICE_ENABLED=1`과 `LIVE_VOICE_ENABLED=1`, LiveKit 서버 및 스트리밍 STT/TTS 설정이 모두 있어야 채팅 화면에 시작 버튼이 나타납니다. 버튼을 직접 눌렀을 때만 마이크 권한을 요청하며, 브라우저는 HTTPS 앱에서 신뢰된 `wss://` 주소로 WebRTC 연결합니다. 사용자 토큰은 해당 세션의 마이크 게시·오디오 구독만 허용하고 최대 10분 유효합니다. LiveKit 표준 JWT의 `iss`에는 API key 식별자가 포함되며, API secret과 서버 설정은 백엔드/전용 워커에만 둡니다. 자격증명은 로그·DB·파일에 기록하지 않습니다. 전용 워커 의존성은 `backend/requirements-livekit-worker.txt`에 분리되어 있습니다.

| 변수 | 기본값 | 설명 |
|---|---:|---|
| `LIVE_VOICE_ENABLED` | `0` | 실시간 음성 kill switch. `VOICE_ENABLED=1`도 함께 필요합니다. |
| `LIVEKIT_URL` | (빈 값) | 브라우저가 접속할 신뢰된 TLS/WSS LiveKit 주소. |
| `LIVEKIT_API_KEY` | (빈 값) | 서버 전용 토큰 발급·워커 디스패치 키. |
| `LIVEKIT_API_SECRET` | (빈 값) | 서버 전용 토큰 서명 비밀. 브라우저로 보내지 않습니다. |
| `DEEPGRAM_API_KEY` | (빈 값) | 별도 워커의 스트리밍 STT 키(한국어 Nova-3). |
| `CARTESIA_API_KEY` | (빈 값) | 별도 워커의 스트리밍 TTS 키(Sonic-3). |
| `CARTESIA_VOICE_ID` | (빈 값) | 운영자가 선택하는 TTS 음성 ID. |

LiveKit 참가자 토큰은 API secret으로 서명되며, 표준 JWT의 `iss` 값으로 API key 식별자를 담습니다([LiveKit 토큰 문서](https://docs.livekit.io/frontends/reference/tokens-grants/)). 이 식별자는 제한된 참가자 토큰에만 나타나고, API secret은 서버 측에 남습니다. 활성화 전에는 서버 버전·TLS/WSS·ICE/TURN 연결 경로를 운영 환경에서 별도로 확인해야 합니다.
