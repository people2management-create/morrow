# Bearer 인증(`AUTH_ALLOW_BEARER`) 끄기 준비

이 문서는 `AUTH_ALLOW_BEARER=0`으로 전환하기 **전에** 누가 아직 Bearer 토큰을 쓰는지 증거를 모으고, 저장소 안의 스크립트를 쿠키 인증으로 옮기고, 되돌리는 방법을 정리한 운영 절차입니다.

- **기본값은 바꾸지 않습니다.** `AUTH_ALLOW_BEARER` 기본값은 계속 `1`이고, 운영 값도 운영자가 결정합니다.
- **`SIGNUP_MODE`·`TOOL_GUARD_MODE`·모델·프록시 설정은 이 절차와 무관합니다.**
- 새 동작은 모두 기본 off입니다: `AUTH_BEARER_AUDIT=0`.
- 마이그레이션은 없습니다(감사는 기존 `audit_log` 테이블을 그대로 씁니다).

관련 파일:

| 파일 | 역할 |
|---|---|
| `backend/app/config.py` | `auth_bearer_audit()` — `AUTH_BEARER_AUDIT` 읽기(기본 off) |
| `backend/app/shared.py` | `current_user`의 Bearer 분기에서 `auth.bearer_used` 기록 |
| `backend/scripts/bearer_usage_report.py` | 읽기 전용 사용량 리포트(`--days N`, `--json`) |
| `backend/scripts/smoke_approval_delete.py` | 쿠키 로그인 + CSRF로 이전된 스모크 스크립트 |
| `backend/test_bearer_audit.py` | 감사·리포트·스모크 스크립트 테스트 |

## 왜 필요한가

준비 점검(`python -m readiness.check`)의 유일한 WARN이 `AUTH_ALLOW_BEARER`입니다. 웹 프런트는 이미 HttpOnly 세션 쿠키 + CSRF로 동작하지만, 예전 Bearer 클라이언트(저장소 밖 스크립트·개인 자동화)가 남아 있으면 끄는 순간 401이 됩니다. 그래서 **끄기 전에** 사용 기록을 모아 이전 대상을 확정합니다.

## 감사에 기록되는 것

`AUTH_BEARER_AUDIT=1`일 때, **Bearer로 인증에 성공한 요청**마다 `audit_log`에 `auth.bearer_used` 한 행을 남깁니다.

- `user_id`(열과 상세 모두), `user_agent`(User-Agent 앞 120자), `route`(쿼리를 뺀 경로 앞 두 구간, 예: `/api/chat`)
- **토큰 문자열은 어디에도 기록하지 않습니다**(감사·로그·응답 모두).
- 같은 사용자·같은 User-Agent는 **시간당 1회**만 기록합니다(중복은 `audit_log` 조회로 판단, 마이그레이션 없음).
- 쿠키 인증 요청과 인증 실패는 기록하지 않으며, 감사 기록 실패는 요청을 막지 않습니다(fail-open).

## 끄기 전 점검표

| # | 단계 | 확인 | 결과 |
|---|---|---|---|
| 1 | 감사 켜기 | 운영 환경에 `AUTH_BEARER_AUDIT=1`을 넣고 백엔드를 재시작한다. `AUTH_ALLOW_BEARER`는 그대로 둔다. | 감사 행이 쌓이는지 다음 날 확인 |
| 2 | N일 관찰 | 최소 7일, 권장 14일. 평소 쓰는 자동화·스크립트·폰을 모두 한 번씩 사용해 본다. | 기간 중 감사가 꺼져 있지 않았는지 확인 |
| 3 | 리포트 0건 확인 | **DB 사본**에서 `python scripts/bearer_usage_report.py --db-copy <사본> --days <N>` 실행. 마지막 줄의 `PASS`/`WARN` 한 줄을 그대로 기록한다. | `PASS — ... 0건 · 끄기 후보` |
| 4 | 폰 쿠키 로그인 확인 | 휴대폰 브라우저에서 재로그인하고 `:8443`에서 로그인·채팅 스트림·이미지·로그아웃이 되는지 확인한다(사용자 몫). | 확인 완료 |
| 5 | Bearer 끄기 | `AUTH_ALLOW_BEARER=0`으로 바꾸고 재시작한다. | 예전 토큰 요청은 `401`, 웹은 정상 |
| 6 | 준비 점검 확인 | `cd backend && python -m readiness.check` — `AUTH_ALLOW_BEARER`가 `PASS`(Bearer 인증 비활성)인지 확인한다. | WARN 해소 |

리포트가 `WARN`이면 5단계로 가지 않습니다. 출력된 「이전이 필요한 클라이언트」 목록(사용자 ID 앞 8자·User-Agent·라우트 접두·마지막 사용)을 보고 해당 클라이언트를 쿠키 인증으로 바꾼 뒤 2단계부터 다시 관찰합니다.

## 1–3단계 명령

운영 DB를 직접 열지 말고 **사본**을 씁니다.

```bash
cd backend

# 1) DB 사본 만들기 (운영 체크아웃에서, 서비스는 그대로 둔다)
python scripts/backup_db.py            # data/backups/daily/agent.daily-<시각>.sqlite3 가 생긴다
#   또는 sqlite3 CLI: sqlite3 agent.sqlite3 ".backup 'bearer-copy.sqlite3'"

# 2) 읽기 전용 리포트 (사본 경로만 넘긴다)
python scripts/bearer_usage_report.py --db-copy data/backups/daily/agent.daily-<시각>.sqlite3 --days 14

# 3) 기계 판독이 필요하면
python scripts/bearer_usage_report.py --db-copy <사본> --days 14 --json
```

리포트는 `mode=ro` + `query_only`로만 열고, 쓰기를 시도하면 실패합니다. 출력에는 사용자 ID 앞 8자만 나오며 원문 토큰은 나오지 않습니다.

`--days` 범위는 1–365일(기본 30일)입니다.

## 5단계 확인 예시

```bash
# Bearer는 401이어야 한다 (토큰 값을 출력하지 않도록 결과 코드만 본다)
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer <예전 토큰>" http://127.0.0.1:<포트>/api/me

# 쿠키 로그인은 그대로 동작해야 한다 (브라우저에서 로그인 후 /api/me 200)
```

주의: `AUTH_ALLOW_BEARER=0`이어도 **세션 행은 삭제되지 않습니다**. 쿠키 세션과 예전 Bearer 토큰은 같은 `sessions` 테이블을 쓰므로, 쿠키 로그인 중인 브라우저는 영향을 받지 않고 예전 토큰만 401이 됩니다.

## 되돌리기(롤백)

1. `AUTH_ALLOW_BEARER=1`로 값을 되돌린다.
2. 백엔드를 재시작한다.
3. 필요하면 `python -m readiness.check`로 WARN이 다시 뜨는지(의도된 상태) 확인한다.

삭제·마이그레이션이 없으므로 데이터 복구는 필요 없습니다. `AUTH_BEARER_AUDIT`는 그대로 두어도 되고, 증거 수집이 끝났으면 `0`으로 되돌립니다(감사 행은 남습니다).

## 예전 토큰 정리

끄기만으로는 `sessions` 행이 남습니다. Bearer를 끈 뒤에는 다음 순서로 정리합니다.

1. 각 계정에서 `POST /api/auth/logout-all`(쿠키 + CSRF) 또는 관리자 CLI로 세션을 폐기한다. `logout-all`은 **현재 세션까지** 폐기하므로 브라우저에서 다시 로그인해야 한다.
2. 비밀번호를 바꾼 계정은 기존 세션이 이미 폐기된다(`POST /api/auth/password`는 현재 세션만 유지).
3. 프런트는 예전 `personal-agent-token`을 `localStorage`에서 읽지 않고 첫 로드에서 지운다(웨이브 2 Track F). 남은 사본이 있다면 브라우저 저장소에서 직접 지운다.
4. 정리 후 `audit_log`의 `auth.bearer_used`·`auth.login` 기록은 삭제하지 않는다(감사 기록).

## 저장소 밖 스모크 키트 이전

저장소 밖(운영자 PC)의 스모크 스크립트가 `Authorization: Bearer <토큰>`으로 로그인하고 있다면 아래처럼 바꿉니다. 저장소 안의 `backend/scripts/smoke_approval_delete.py`는 이미 이 방식으로 이전되어 있습니다.

1. **로그인은 쿠키로**: `POST /api/auth/login`에 `{"email": ..., "password": ...}`를 보내고, 응답의 `Set-Cookie`에서 `morrow_session`(HttpOnly)과 `morrow_csrf`를 받는다. `httpx.Client`/`requests.Session`은 쿠키를 자동 저장한다.
2. **쓰기 요청에는 CSRF 헤더**: `morrow_csrf` 쿠키 값을 그대로 `X-CSRF-Token` 헤더에 넣는다(읽기 GET은 불필요).
3. **자격 증명은 환경변수로**: 비밀번호를 인자(argv)나 로그에 남기지 않는다. 저장소 스크립트는 `MORROW_SMOKE_EMAIL`·`MORROW_SMOKE_PASSWORD`(이름 변경 가능: `--email-env`, `--password-env`)를 읽는다.
4. **세션 확인**: 로그인 직후 `GET /api/me`가 200인지 확인해 쿠키 세션이 실제로 동작하는지 본다.
5. **정리**: 스크립트가 만든 대화·승인은 같은 쿠키 세션으로 삭제한다.

예시(파이썬):

```python
import httpx

with httpx.Client(base_url="http://127.0.0.1:<비운영 포트>", timeout=120) as client:
    login = client.post("/api/auth/login", json={"email": email, "password": password})
    login.raise_for_status()
    csrf = {"X-CSRF-Token": client.cookies["morrow_csrf"]}
    assert client.get("/api/me").status_code == 200
    client.post("/api/integrations/demo-calendar/connect", headers=csrf).raise_for_status()
```

저장소 스크립트의 안전장치(루프백·비운영 포트만 허용, 본문·토큰 미출력)는 그대로 유지합니다.

## 범위 제한 토큰: **별도 결정 필요**

"읽기 전용", "특정 API만", "짧은 만료" 같은 **범위 제한 토큰**은 이번 작업에서 구현하지 않았습니다. 필요하면 별도 결정·설계가 필요합니다(토큰 범위 모델, 발급·폐기 API, 감사, 프런트 노출 정책). 그 전까지 외부 자동화의 표준 경로는 **쿠키 세션 + CSRF**입니다.

## 하지 말 것

- 운영 DB를 리포트에 직접 넘기지 않는다(항상 사본).
- 토큰·쿠키·비밀번호를 문서·로그·PR 본문·스크린샷에 남기지 않는다.
- `AUTH_ALLOW_BEARER`·`SIGNUP_MODE` 기본값을 코드에서 바꾸지 않는다.
- 준비 점검(`readiness/check.py`)을 고쳐 WARN을 없애지 않는다. WARN은 **설정을 바꿔서** 해소한다.
