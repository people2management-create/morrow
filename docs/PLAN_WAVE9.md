# Morrow Wave 9 계획

- 작성일: 2026-12-12 (Asia/Seoul)
- 검증·갱신: 2026-12-12 (`main` @ `0a604e5` 코드 대조 반영)
- 기준 코드: `main` @ `0a604e5` (PR #124 D12b-calendar-tz 병합, 2026-12-09)
- 상태 기준 문서: `docs/ROADMAP_FOR_CUE.md` (2026-12-09 갱신본, 1531줄)
- 전제: 웨이브 1–7 + 병렬 트랙 D1–D12b 전부 병합 완료. 열린 이슈·PR 0건. 코드 내 TODO/FIXME 0건.
- 운영: 맥미니 uvicorn 8000번. judge 모델 gemma는 끄면 안 됨.

## 1단계 — 바로 할 일 (각각 별도 브랜치·PR)

### P1. MCP `run` 승인 우회 틈 막기 (S, 보안, 담당: 피클)
- **근거**: 로드맵 D12-tools-hardening 행에 기록된 설계상 틈. `backend/app/tools/mcp_tools.py`의 `build_mcp_tools`(110행)가 `read_only`가 아닌 외부 MCP 도구(`"external"`)에도 `_run`(84행)을 그대로 핸들러로 연결해, 에이전트 루프(`risk != "read"` → `request_approval`)를 거치지 않고 `tool.run(...)`을 직접 부르면 승인 없이 원격 호출이 실행된다.
- **수정**:
  1. `backend/app/tools/mcp_tools.py`: `read_only`(`"read"`) 도구는 계속 `_run`으로 실행하고, `read_only`가 아닌 외부 도구(`"external"`)의 `handler`만 차단 핸들러(예: `_blocked` — 승인 후 `mcp.call` 경로로만 실행 안내 및 `ToolResult(False, ...)` 반환)로 바꾼다.
  2. `backend/test_mcp_integration.py`(218–221행 부근): `echo_tool.run(...)` 직접 호출이 `ok is True`가 아니라 차단(`ok is False`)되도록 기대치를 바꾼다.
  3. `backend/test_tool_registry_invariants.py`(28–35행): D12에서 기록해 둔 `EXEMPT_EXTERNAL_PREFIX = "mcp_"` 예외를 제거하고, `APPROVAL_ONLY_HANDLERS`에 새 차단 핸들러를 추가해 모든 `external` MCP 도구가 불변 조건을 직접 통과하도록 한다.
- **수용**: 외부 MCP 도구(`external`)의 직접 `run` 호출이 승인 없이 실행되지 않음(`read_only` MCP 도구는 정상 동작). 승인 경로(`request_approval` → 승인 → `mcp.call` 실행)는 그대로 동작. strict 백엔드 pytest(`REQUIRE_SQLITE_VEC=1`, xfail 0), Ruff 통과, CI 초록.

### P2. "일정 정리" 제안 토스트 한 줄 정리 (XS, 담당: 큐)
- **근거**: 로드맵 D11-native-calendar 행. 채팅 첫 화면 "일정 정리" 제안(`frontend/app/page.tsx` 652행)이 Google 미연결이면 `"Google Calendar를 먼저 연결해 주세요."`(또는 미설정 시 `"Google OAuth 설정이 필요합니다."`) 토스트(`setError`)를 띄우는데, 자체 캘린더가 생긴 지금은 맞지 않는다. D9 소유 구역이라 후속 한 줄 과제로 적혀 있다.
- **수정**: `frontend/app/page.tsx` 652행에서 Google 미연결 토스트 분기(`if (!integration?.connected) setError(...)`)를 제거하고 `setView("calendar")`만 남긴다(자체 캘린더로 바로 이동). `page.tsx`의 일정 탭·제안 구역만 건드린다.
- **수용**: Google 미연결 상태에서 "일정 정리"를 눌러도 연결 토스트가 안 뜨고 자체 캘린더로 간다. 프런트 typecheck·build·테스트 통과, CI 초록.

### P3. 로드맵 상태 동기화 (XS, 문서, 담당: 피클)
- **근거**: `docs/ROADMAP_FOR_CUE.md`의 진행 현황 표와 「남은 구현」 표에 이미 병합된 트랙들이 이전 상태로 남아 있다.
  - 진행 현황 표(75–79행): `D12b-calendar-tz` 남은 것 칸(`"PR CI 확인·병합 대기"`), `P2-1 음성 대화`(`"진행 중 (1단계 D9 PR #117)"`), `P2-2 멀티모달 입력`(`"부분 완료 (D7 PR #113 열림; ...)"`), `P2-4 메신저 채널`(`"PR #112의 CI·병합 대기"`) — 넷 다 이미 병합 완료(`#124` `0a604e5`, `#117` `9018918`, `#113` `b5bc138`, `#112` `147f4bf`).
  - 진행 현황 표(18행) 및 「남은 구현」 표 8번(120행): `P0-0` / `P0-0 잔여`가 `"부분 완료"` 및 `shared.py` 분해·레거시 픽스처 미완료 상태로 남아 있으나, `W7-legacy-fixture`([PR #87](https://github.com/people2management-create/morrow/pull/87))와 `W7-shared-split`([PR #105](https://github.com/people2management-create/morrow/pull/105), `e4bd79a`)이 이미 병합 완료됐다(Ruff 규칙 확대 범위만 남았거나 완료 처리).
  - 「남은 구현」 표(105–135행): 기준 시점이 `2026-12-09 main @ 271b73a`로 멈춰 있어 `11번(#81·관측 프런트 화면)`, `13번(P1-4b/D8)`, `18번(P2-7/D5)`, `19번(P2-2/D7)`, `20번(P2-1/D9·P2-4/D10)`, `21번(D1–D12b)`이 모두 미병합·진행 중 상태로 남아 있다.
- **수정**:
  1. 진행 현황 표의 `D12b`, `P2-1`, `P2-2`, `P2-4`, `P0-0` 행을 `0a604e5` 실제 병합 상태에 맞게 갱신한다.
  2. 「남은 구현」 표의 기준 시점 및 8·11·13·18·19·20·21번 행을 `0a604e5` 기준으로 동기화한다(코드 완료/기본 off 항목은 사용자 활성화 대기 상태로 정리).
- **수용**: 로드맵의 상태 표기가 `0a604e5` 실제 병합 상태와 일치한다. 문서만 바꾸므로 테스트 변경 없음.

## 2단계 — 계획 확정 뒤 설계부터 (사용자 결정 필요)

### P4. P2-1 2단계 LiveKit 실시간 음성 (M–L, 담당: 큐)
- 1단계 푸시투토크 STT/TTS(D9, PR #117)는 완료. 실시간 대화만 남았다.
- 순서: 설계 문서 PR 먼저. 쟁점은 맥미니 LiveKit 서버(1.13.11) 재사용 여부, 방·토큰·연결 방식, 플래그 기본 off. 설계 확정 뒤 구현 PR.
- 운영에서 켜는 것은 사용자 결정.

### P5. P2-3 규칙 기반 다중 라우팅 (M, 조건부)
- `LLM_PROFILES`식 규칙 기반 라우팅은 아직 없다. 로드맵에도 "필요가 생기면"으로 돼 있다.
- 할지 말지부터 정한다. 정해지면 그때 명세를 적는다.

## 시작 금지 / 보류 (손대지 말 것)
- **J3c 판단 필터 enforce, J2c 답변 막기/보강**: 미착수. 로드맵이 shadow 1–2주 관찰 + 사용자 승인 전에는 시작 금지라고 못 박았다.
- **P2-6 시간축 지식 그래프**: 보류 유지. 경량 대안(#81 주제·에피소드 기억)이 있고 효과 측정 뒤 판단한다.
- **P0-0 잔여**: W7-legacy-fixture(PR #87)와 W7-shared-split(PR #105)이 둘 다 병합돼 별도 코드 과제 없음(문서 동기화만 P3에서 처리).

## 사용자 몫 (코드 작업 아님)
- 플래그 켜기 판단: `SUBAGENTS_ENABLED`, `PUSH_EVENTS_ENABLED`, `MCP_LOCAL_SCHEMA_CHECK` warn→1, `SYSTEM_PROMPT_INCLUDE_DATE=1`, `VERIFIER_TIMEOUT_SECONDS` 값, `SCHEDULER_ENABLED`, `#81` 플래그들, `GOOGLE_SCOPES_GMAIL`, `VOICE_ENABLED`, `MODEL_SUPPORTS_VISION`, `DOC_VISION_OCR_ENABLED`, `CHANNELS_ENABLED`.
- 폰 쿠키 로그인 확인 → 그 뒤 `AUTH_ALLOW_BEARER` 정책 결정.
- 샌드박스 이미지 pull, 실제 외부 MCP 서버 스모크, 리랭커 채택, N4 데모 캘린더 자동 대체 정책.

## 공통 규칙 (로드맵 D1–D11 공통 규칙과 동일)
1. 항목마다 별도 브랜치·PR. 각 PR은 자기 항목만 고친다. 부분만 된 것을 완료로 쓰지 말 것.
2. 새 동작은 모두 기본 off. 새 환경 변수는 꺼짐 또는 기존 동작 기본값으로 `backend/.env.example`과 README에 적는다.
3. 병합 전 필수: strict 백엔드 pytest(`REQUIRE_SQLITE_VEC=1`, xfail 0), `ruff check`, 프런트 typecheck·build·테스트, CI 초록.
4. 운영 서버·운영 체크아웃·`.env`·`.env.local`·`AGENT_MODE`·모델·사이드카·판단 모델·리랭커·Colima/Docker 설정은 건드리지 않는다. `docker pull`·`docker run` 금지.
5. 비밀(토큰·VAPID 키·쿠키 값·금고 값)과 개인 경로·사설 호스트 이름은 코드·로그·감사·문서·PR 본문에 쓰지 않는다.
