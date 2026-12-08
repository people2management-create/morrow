# 백엔드 3종 보완: 예약 프리플라이트 · 도구 파라미터 가드 · SQLite 동시성

이 문서는 이번 PR이 추가한 세 가지 백엔드 기능의 동작과 운영 설정을 정리한다. 세 기능 모두 기본값에서 기존 동작을 깨지 않도록 설계했고, 새 마이그레이션은 `0019` 하나뿐이다.

## 1. 예약 작업 프리플라이트 (`#4`)

예약 작업에 **경량 조건**을 붙이면, 스케줄러가 LLM·워커를 깨우기 전에 틱 스레드에서 그 조건을 먼저 확인한다.

- 평가 위치: `SchedulerService.tick()` — 놓친 실행·`AGENT_MODE` 확인 뒤, 실행 클레임 전.
- 결과가 **skip**이면 `schedule_runs`에 `skipped` 한 줄과 사유만 남기고 `next_run_at`을 다음 회차로 넘긴다(에이전트·모델·승인 생성 없음).
- 결과가 **run**이면 관찰값(상태·다이제스트)을 같은 트랜잭션에서 저장하고 정상 실행한다.
- **fail-open**: 프로브 오류·시간 초과·해석 실패는 실행을 막지 않는다(경고 로그만). 프리플라이트는 최적화이지 차단 장치가 아니다.
- `run-now`(수동 실행)는 사용자의 명시적 요청이므로 프리플라이트를 건너뛴다.

설정 예시(`POST /api/schedules`, `PATCH /api/schedules/{id}`의 `preflight`):

```json
{
  "kind": "http",
  "url": "https://status.example.com/releases.json",
  "expect_status": [200],
  "body_contains": "release",
  "json_field": "latest.version",
  "on_change": true
}
```

- `expect_status` 기본값은 200–299, `body_contains`/`json_field`는 선택.
- `json_field`는 점 표기 경로로 JSON 값을 꺼내 그 값만 비교한다. 응답 본문은 저장하지 않고 SHA-256 다이제스트(32자)만 `schedules.preflight_state_json`에 남긴다.
- `on_change=true`이면 직전 다이제스트와 같을 때 건너뛴다(`preflight_unchanged`).
- 리다이렉트는 따라가지 않는다(3xx는 상태 코드로 판정). 사설·루프백·`.internal` 대상은 기본적으로 거부되며, 프리플라이트는 그 경우 fail-open으로 실행한다.

감사 로그: `scheduler.preflight_skipped`(`preflight_reason` 포함), 생성/수정 감사에 `preflight` 여부 기록.

환경 변수: `SCHEDULER_PREFLIGHT_ENABLED`(기본 1), `SCHEDULER_PREFLIGHT_TIMEOUT`(기본 5초), `SCHEDULER_PREFLIGHT_MAX_BYTES`(기본 64KiB), `SCHEDULER_PREFLIGHT_ALLOW_PRIVATE`(기본 0).

## 2. 도구 실행 직전 파라미터·조건 대조 가드 (`#6`)

외부 변경·승인 대상 도구를 실행하기 **직전**에, 사용자가 이번 턴에 말한 조건과 실제 호출 인자를 결정적으로 대조한다(`app/services/param_guard.py`). 모델을 호출하지 않고 추측하지 않는다.

대조 항목:

| 항목 | 사용자 지시에서 읽는 것 | 호출 인자에서 보는 것 |
|---|---|---|
| 날짜 | `2026-12-10`, `12월 10일`, `12/10`, `오늘/내일/모레/글피` | `starts_at`, `ends_at`, `run_at`, `date`, `deadline` 등 |
| 시각 | `오후 3시`, `15:30`, `3시 30분` | 위 날짜 필드의 시각(지시에 분이 없으면 시만 비교) |
| 금액 | `5만원 이하`, `3만원까지`, `최대 10,000원` | `amount`, `price`, `total`, `cost` 등 |
| 수신자 | 이메일 주소 | `to`, `recipient`, `email`, `cc` 등 |

- **불일치**(high confidence)는 `block` 모드에서 실행·승인 생성 전에 차단하고(`warn`에서는 감사만), `tool_result`에 `denied`와 한국어 사유를 남긴다. 감사: `tool.param_guard_blocked`.
- **누락/불확실**(필드 이름이 달라 확인 불가 등)은 경고만 남긴다. 감사: `tool.param_guard_warning`.
- 2차 방어: 승인 생성 함수(`insert_approval`)도 같은 페이로드를 지시와 다시 대조해, 어긋나면 승인 카드 자체를 만들지 않는다(`HTTPException 400`, 감사 `approval.param_guard_blocked`).
- 지역 효과만 있는 도구(`save_memory_proposal`, `generate_image`)는 대조 대상에서 제외한다(날짜·금액·수신자가 없음).
- `verifier.py`는 답변 저장 뒤 비동기 shadow 검증이라 실행 전 경로가 아니다. 그래서 이번 가드는 `agent_loop.py` + `approvals.py` 두 지점에만 붙였다.

환경 변수: `TOOL_GUARD_MODE` = `warn`(기본, 감사만) / `block` / `off`. 알 수 없는 값도 `warn`.

기본값을 `warn`으로 둔 이유: 한국어 날짜 추출은 휴리스틱이라 "오늘 회의 끝나고 다음 주 화요일 3시로…"처럼 문맥상의 "오늘"만 잡히면 정상 요청이 `date_mismatch`로 차단될 수 있다. `tool.param_guard_warning` / `approval.param_guard_warning` 감사 로그로 오탐률을 확인한 뒤 운영자가 `block`으로 올린다.

## 3. SQLite WAL · 동시성 보완 (`#7`)

`app/database.py`의 모든 연결이 같은 설정을 쓴다.

- `PRAGMA journal_mode=WAL`(설정으로 끌 수 있음), `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout`(설정값), `PRAGMA foreign_keys=ON`.
- 연결 `timeout`도 같은 busy timeout을 따른다.
- `COMMIT`이 `database is locked`로 실패하면 트랜잭션을 유지한 채 지수 백오프로 재시도하고, 그래도 실패하면 원래 오류를 올린다. 잠금이 아닌 `OperationalError`는 즉시 올린다.
- `database.retry_locked(operation)` — 잠금 때문에만 실패한 작업을 통째로 다시 실행할 때 쓰는 공용 헬퍼.
- `init_db()`는 WAL 헤더가 생기기 전에 "백업이 필요한 기존 파일인지"를 먼저 판단한다(빈 DB에 백업 폴더가 생기지 않음).

환경 변수: `SQLITE_WAL_ENABLED`(기본 1), `SQLITE_BUSY_TIMEOUT_MS`(기본 5000), `SQLITE_COMMIT_RETRIES`(기본 3), `SQLITE_COMMIT_RETRY_DELAY_MS`(기본 50).

## 테스트

```bash
cd backend
REQUIRE_SQLITE_VEC=1 python -m pytest -q
```

- 신규: `test_database_concurrency.py`(7), `test_scheduler_preflight.py`(10), `test_param_guard.py`(7)
- 기존 스위트 포함 전체 통과(main `cfc98f9` 기준 **543 passed, 1 skipped**), `ruff check --config ruff.toml .` 통과
