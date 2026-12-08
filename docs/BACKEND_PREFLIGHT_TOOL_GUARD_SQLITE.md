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

여러 환경 변수를 추가했다: `SCHEDULER_PREFLIGHT_ENABLED`(기본 1), `SCHEDULER_PREFLIGHT_TIMEOUT`(기본 5초), `SCHEDULER_PREFLIGHT_MAX_BYTES`(기본 64KiB), `SCHEDULER_PREFLIGHT_ALLOW_PRIVATE`(기본 0). 모두 `backend/.env.example`에 값과 설명이 들어 있다.

## 2. 도구 실행 직전 파라미터·조건 대조 가드 (`#6`)

외부 변경·승인 대상 도구를 실행하기 **직전**에, 사용자가 이번 턴에 말한 조건과 실제 호출 인자를 결정적으로 대조한다(`app/services/param_guard.py`). 모델을 호출하지 않고 추측하지 않는다.

대조 항목:

| 항목 | 사용자 지시에서 읽는 것 | 호출 인자에서 보는 것 |
|---|---|---|
| 날짜 | `2026-12-10`, `12월 10일`, `12/10`, `오늘/내일/모레/글피`, `이번 주 화요일`, `다음 주 화요일`, `다다음 주 월요일`, 맨 `화요일` | `starts_at`, `ends_at`, `run_at`, `date`, `deadline` 등 |
| 시각 | `오후 3시`, `15:30`, `3시 30분` | 위 날짜 필드의 시각(지시에 분이 없으면 시만 비교) |
| 금액 | `5만원 이하`, `5만원 미만`, `3만원까지`, `최대 10,000원` | `amount`, `price`, `total`, `cost` 등 |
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

**백업 주의:** WAL 모드에서는 최근 쓰기가 `agent.sqlite3-wal`에 남아 있으므로 DB 파일을 `cp`로 복사하지 말고 `sqlite3 data/agent.sqlite3 ".backup <대상>"`(SQLite 온라인 백업)을 쓴다. 마이그레이션 직전 자동 백업도 같은 백업 API를 쓰며 `PREMIGRATION_BACKUP_KEEP`(기본 2, PR #80)개만 남긴다. 절차는 README 「백업과 복원 (SQLite WAL)」.

## 4. PR #78 후속 보완

1. **상대 요일 파싱**: `param_guard.extract_constraints`가 `이번 주/다음 주/다다음 주`(+ `금주`, `차주`, `그다음 주`, 붙여쓰기) + 요일을 기준 시각·타임존의 주(월요일 시작)로 환산한다. 접두사가 없는 `화요일`은 가장 가까운 해당 요일(오늘 포함)로 읽고, `3월 2일 월요일`처럼 날짜가 이미 있는 문장에서는 요일 후보를 더하지 않는다. 이미 지난 `이번 주 X`는 다가오는 X도 함께 후보로 둔다. 이 보완으로 "오늘 회의 끝나고 다음 주 화요일 3시로…"가 `block` 모드에서도 `date_mismatch`로 거부되지 않는다(`test_param_guard.py`).
2. **`미만`과 `이하` 구분**: `5만 원 미만`은 50,000원도 초과로 판정하고(`amount_cap=50000`, `amount_cap_exclusive=True`), `5만 원 이하`·`최대 5만 원`·`까지`는 50,000원을 통과시킨다. 한 문장에 한도가 여럿이면 가장 좁은 한도를 쓰고, 값이 같으면 `미만`이 더 엄격한 해석이다.
3. **차단 감사 로그 영속화**: `insert_approval`이 파라미터 가드로 400을 올리면 호출자 트랜잭션이 롤백되어 같은 커넥션에 쓴 `approval.param_guard_blocked` 행도 사라졌다. 이제 이 행은 독립 커넥션(`BEGIN IMMEDIATE` + 즉시 커밋, 짧은 busy timeout·재시도)으로 기록해 롤백 뒤에도 남는다. 호출자가 쓰기 잠금을 오래 쥐고 있어도 거부 자체는 그대로 진행되고, 이때는 상세를 오류 로그에 남긴다.
4. **Preflight DNS 리바인딩 방지**: 검증과 접속이 같은 DNS 응답을 쓰도록 호스트 이름을 한 번만 해석하고, 검증을 통과한 IP로 접속을 고정한다. `Host` 헤더는 원래 호스트 이름(포트 포함)을 유지하고, HTTPS는 `sni_hostname` 확장으로 SNI와 인증서 검증이 여전히 원래 호스트 이름을 대상으로 한다. 주소 리터럴은 해석 없이 그대로 쓰며, 응답한 주소가 여럿이면 앞 주소 접속 실패 시 검증된 다음 주소로 넘어간다.
5. **`.env.example`**: 위 3·4번과 도구 가드가 추가한 키(`TOOL_GUARD_MODE`, `SCHEDULER_PREFLIGHT_*` 4개, `SQLITE_*` 4개)를 플레이스홀더와 설명으로 채웠다. 실제 값·실제 호스트 이름·비밀값은 넣지 않았다.

## 테스트

```bash
cd backend
REQUIRE_SQLITE_VEC=1 python -m pytest -q
```

- 신규: `test_database_concurrency.py`(7), `test_scheduler_preflight.py`(22 수집, 이번 후속 6개 포함), `test_param_guard.py`(12 수집, 이번 후속 4개 포함)
- 기존 스위트 포함 전체 통과(main `cda288a` + 이번 후속 기준 **560 passed, 1 skipped**), `ruff check --config ruff.toml .` 통과
