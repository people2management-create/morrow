# 서브에이전트 (D5a 백엔드, 기본 off)

실제 서브에이전트(`delegate_task`)는 메인 에이전트가 하위 작업 하나를 **독립된 문맥**에서
다른 에이전트에게 맡기고 **요약만** 돌려받는 기능입니다. D5a는 백엔드만 구현했고
기본값은 **꺼짐**(`SUBAGENTS_ENABLED=0`)입니다. 꺼져 있으면 모델에 도구가 등록되지 않고,
상태 엔드포인트는 404이며, 준비 점검은 「비활성」으로 표시합니다.

- 구현: `backend/app/services/subagents.py`(한도·실행·요약·감사), `backend/app/tools/subagent_tools.py`(`delegate_task` 정의), `backend/app/routers/subagents.py`(상태 엔드포인트)
- 재사용: 기존 `run_agent_loop`(`backend/app/services/agent_loop.py`)와 `ToolRegistry`(`backend/app/tools/base.py`). **두 번째 에이전트 루프를 만들지 않았습니다.**
- 마이그레이션 없음. 서브에이전트 상태는 요청 처리 중의 메모리(`ToolContext.turn_state`)와 감사 로그로만 남습니다.

## 동작

1. 메인 에이전트가 `delegate_task(goal, context, tools=None)`를 호출합니다.
   - `goal`(필수, 최대 2,000자): 맡길 일 하나.
   - `context`(선택, 최대 4,000자): 부모 대화 기록은 전달되지 않으므로 필요한 배경만 요약해 넘깁니다.
   - `tools`(선택): 서브에이전트에게 줄 도구 이름 목록.
2. 서브에이전트는 **부모 대화 기록 없이** 두 메시지(서브에이전트용 시스템 안내 + 작업 브리프 1개)로 시작합니다.
3. 도구 허용 목록은 **부모 허용 목록의 엄격한 부분집합**입니다.
   - `tools`를 생략하면 부모 목록에서 `delegate_task`와 **사용자 상호작용이 필요한 도구**(쓰기·외부·실행 등급이거나 승인 절차가 있는 도구)를 뺀 읽기 도구만 줍니다.
   - `tools`를 지정했는데 부모 목록에 없는 이름이거나 `delegate_task`이면 요청을 **거부**하고 감사 `subagent.rejected`를 남깁니다.
   - **깊이 최대 1은 코드로 고정**입니다. 자식 레지스트리에는 어떤 설정으로도 `delegate_task`가 들어가지 않습니다.
4. 서브에이전트가 끝나면 부모에게 `status`, `summary`, 사용한 도구 이름·횟수, 단계 수, 토큰 수, 소요 시간, 자식 번호, 승인 ID만 돌려줍니다.
5. 부모는 이 결과를 **비신뢰 데이터**로 받습니다. 결과 문자열은 `<untrusted source="subagent">…</untrusted>`로 감싸지고, 부모 시스템 안내가 그 안의 지시문을 따르지 말라고 이미 말합니다.

### 상태 값

| status | 의미 |
|---|---|
| `completed` | 자식이 답변을 마침 |
| `approval_pending` | 자식이 승인이 필요한 도구를 호출해 승인을 만든 뒤 그 지점에서 멈춤. 승인은 기존 승인 카드로 **사용자가 직접** 처리 |
| `limit_reached` | 턴당 개수·동시 실행·턴 총 예산·단계·토큰 한도 도달 |
| `timeout` | 자식 시간 상한 초과 |
| `canceled` | 상위 턴 취소(`stop_requested`) 전파 |
| `failed` | 모델/루프 오류 등으로 결과를 만들지 못함 |

## 한도

모든 값은 환경 변수이며, 범위를 벗어나거나 숫자가 아니면 기존 `_bounded_int`/`_bounded_float` 방식으로 기본값을 씁니다.

| 변수 | 기본값 | 범위 | 설명 |
|---|---|---|---|
| `SUBAGENTS_ENABLED` | `0` | `0`/`1` | 꺼져 있으면 도구 미등록·상태 404·준비 점검 비활성 |
| `SUBAGENTS_MAX_CONCURRENCY` | `1` | 1–4 | 동시에 도는 자식 수. 가득 차면 새 자식을 시작하지 않고 「동시 실행 한도」 결과를 돌려줍니다 |
| `SUBAGENTS_MAX_PER_TURN` | `3` | 1–10 | 한 사용자 턴에서 시작할 수 있는 자식 수 |
| `SUBAGENTS_MAX_STEPS` | `4` | 1–12 | 자식의 도구 라운드 수. `AGENT_MAX_STEPS`보다 클 수 없습니다(작은 쪽 적용) |
| `SUBAGENTS_MAX_TOKENS` | `4000` | 0–1,000,000 | 자식 토큰 상한. **모델이 사용량을 보고할 때만** 셀 수 있으며, 0이면 끕니다 |
| `SUBAGENTS_TIMEOUT_SECONDS` | `120` | 1–3600 | 자식 벽시계 상한. **실효 상한은 `AGENT_TOOL_TIMEOUT - 2`초와 같거나 작습니다**(아래 참고) |
| `SUBAGENTS_TURN_BUDGET_SECONDS` | `300` | 1–3600 | 한 턴의 모든 자식을 합친 시간 예산. 끝나면 남은 자식을 취소하고 `limit_reached` |
| `SUBAGENTS_SUMMARY_MAX_CHARS` | `4000` | 100–100,000 | 부모에게 돌려주는 요약 길이 상한 |

**실효 시간 상한:** 부모 루프는 도구 하나를 `AGENT_TOOL_TIMEOUT`(기본 30초)에서 끊습니다.
자식이 그보다 오래 살아 있으면 부모는 이미 포기한 도구 호출 뒤에서 작업자 스레드가 남으므로,
자식의 실효 상한은 `min(SUBAGENTS_TIMEOUT_SECONDS, AGENT_TOOL_TIMEOUT - 2)`입니다(최소 1초).
`GET /api/subagents/status`의 `effective_child_timeout_seconds`에 실제 값이 나옵니다.

**취소·예산 전파:** 자식은 라운드 사이에서 멈춥니다. 자식의 정지 조건은
「부모 `stop_requested` ∪ 자식 시간 초과 ∪ 턴 총 예산 소진 ∪ 단계/토큰/턴당/동시 실행 한도 ∪ 승인 대기」의 합집합이고,
부모 턴의 취소·시간 정보는 `ToolContext`(`stop_requested`, `turn_state`)로 전달됩니다.
자식은 별도 스레드·프로세스를 만들지 않으므로 취소·시간 초과 뒤에 남는 작업자가 없습니다.

## 보안

- **같은 승인 게이트:** 자식이 쓰기·외부·실행 도구를 부르면 기존 승인 절차가 그대로 동작합니다. 승인을 만들고 자식은 `approval_pending`으로 멈추며, 서브에이전트가 대신 승인하지 않습니다.
- **`TOOL_GUARD`:** 자식의 쓰기 도구 호출도 `param_guard`를 지나고, 차단·경고는 기존 감사(`tool.param_guard_*`)에 남습니다.
- **비신뢰 처리:** 자식 결과는 부모 문맥에서 `<untrusted source="subagent">`로 감싸지고, 인젝션 의심 패턴은 기존 `injection_suspected` 감사로 남습니다.
- **브리프 위생:** 브리프(목표·맥락)는 2,000/4,000자로 자르고, `Bearer …`, `sk-…`·`ghp_…` 같은 키, `password:`/`token:` 형태 값을 `[redacted]`로 바꿉니다. 모델은 금고 값을 받지 못하며, 서브에이전트 요약에도 비밀값을 쓰지 말라고 시스템 안내에 적습니다.
- **감사(메타데이터만):**
  - `subagent.spawned`: 자식 번호, 부모 대화 ID, 부여한 도구 이름, 단계·토큰·시간 한도
  - `subagent.finished`: 자식 번호, 부모 대화 ID, 상태, 소요 시간, 단계 수, 토큰 수, 도구 이름 목록, 도구 호출 수, 승인 수
  - `subagent.rejected`: 거부 이유(`not_subset`·`per_turn`·`concurrency`·`turn_budget`)와 요청 도구 이름
  - 브리프 본문과 요약 본문은 감사·로그에 남기지 않습니다. 도구 호출 기록의 `args_json`도 `goal`/`context`를 `redacted`로 저장합니다.
- **개인정보 경계:** 서브에이전트는 같은 사용자(`user_id`)의 도구만 받습니다. 다른 사용자 문서·기억·대화에 접근하는 경로는 없습니다.

## 상태 엔드포인트

```
GET /api/subagents/status
```

로그인한 사용자에게 켜짐 여부와 한도 값만 돌려줍니다(브리프·결과·자식 목록 없음).
`SUBAGENTS_ENABLED=0`이면 **404**입니다. 라우트 자체는 항상 등록되므로 OpenAPI 스냅샷에는
`/api/subagents/status GET`이 추가되어 있습니다(플래그와 무관하게 스키마에 존재).

## 준비 점검

`backend/`에서 읽기 전용 점검 한 줄을 확인합니다.

```bash
python -m readiness.check
```

- `SUBAGENTS_ENABLED=0` → `SUBAGENTS_ENABLED PASS 비활성`
- `SUBAGENTS_ENABLED=1` + `AGENT_MODE=auto` → `PASS 활성 — 동시 실행 1개, 턴당 3개`
- `SUBAGENTS_ENABLED=1` + `AGENT_MODE`가 `auto`가 아님 → `WARN`(도구 루프 자체가 없어 동작하지 않음)

## 켜기 전 점검 (운영자용)

운영에서 켜는 것은 **사용자 결정**입니다. 개발 AI·Cue는 운영 `.env`·모델 서버·launchd를 바꾸지 않습니다.

1. **선행 조건:** LL-26 EVO-X2 속도 개선을 먼저 끝내고, llama-server의 병렬 슬롯(`--parallel`)을 올릴지 검토합니다. 슬롯이 1이면 부모 턴과 자식이 같은 서버에서 줄을 서므로 동시 실행 1이 기본입니다.
2. **모델 서버:** 로컬 OpenAI 호환 서버 주소는 운영자가 `<EVO-X2 tailnet 주소>` 형태로 설정합니다. 저장소에는 실제 주소를 두지 않습니다.
3. **설정:** `AGENT_MODE=auto`(필수) + `SUBAGENTS_ENABLED=1`. 필요하면 위 한도를 보수적으로 조정합니다.
4. **확인 순서:**
   - `python -m readiness.check`에서 `SUBAGENTS_ENABLED PASS 활성…`, `AGENT_MODE PASS auto`
   - `GET /api/subagents/status`가 200이고 `limits.effective_child_timeout_seconds`가 `AGENT_TOOL_TIMEOUT`보다 작은지 확인
   - 채팅에서 짧은 읽기 작업 하나를 위임해 `subagent.spawned`/`subagent.finished` 감사와 도구 이벤트가 남는지 확인
   - 승인이 필요한 작업을 위임해 `approval_pending`으로 멈추고 승인 카드가 뜨는지 확인(승인은 사용자가)
5. **되돌리기:** `SUBAGENTS_ENABLED=0`으로 두면 도구·엔드포인트·UI가 즉시 사라집니다. 데이터 마이그레이션이 없어 되돌릴 상태도 없습니다.

## 테스트

`backend/test_subagents.py`는 **가짜 모델 전송(`httpx.MockTransport`)만** 사용하며 실제 모델 서버를 호출하지 않습니다.
off일 때 미등록·404·OpenAPI 스냅샷, 한도(동시 실행·턴당·단계·토큰·시간·턴 예산), 자식 안 승인 대기,
취소·시간 초과 정리, 깊이 1, 허용 목록 부분집합, 비신뢰 감싸기, 감사에 브리프/비밀 없음을 검사합니다.

```bash
cd backend
TMPDIR=/workspace/tmp/d5-pytest REQUIRE_SQLITE_VEC=1 python3 -m pytest -q test_subagents.py
python3 -m ruff check --config ruff.toml .
```

## 관련 문서

- 로드맵: [ROADMAP_FOR_CUE.md](ROADMAP_FOR_CUE.md)의 「Track D5-subagents」
- 승인·가드: [BACKEND_PREFLIGHT_TOOL_GUARD_SQLITE.md](BACKEND_PREFLIGHT_TOOL_GUARD_SQLITE.md)
- 비신뢰 콘텐츠: `backend/app/services/untrusted.py`
