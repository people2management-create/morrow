# 브라우저 자동화 + 시크릿 금고 (P0-6)

서버 측 브라우저 세션과 암호화된 시크릿 금고를 추가한다. 두 기능은 **기본적으로 꺼져 있고**
(`BROWSER_ENABLED=0`, `VAULT_ENCRYPTION_KEYS`/`VAULT_ENCRYPTION_KEY` 미설정) 켜지 않으면 어떤
브라우저도 뜨지 않고 어떤 비밀도 저장되지 않는다.

- 마이그레이션: `backend/app/migrations/0023_vault_and_browser.sql`, `0024_vault_cards_metadata_only.sql`
- 금고: `backend/app/services/vault.py`, `backend/app/routers/vault.py`, 키 회전 CLI `backend/scripts/rotate_vault_keys.py`
- 브라우저 세션: `backend/app/services/browser_session.py`
- 실제 드라이버: `backend/app/services/browser_playwright.py`
- DNS 고정 프록시: `backend/app/services/browser_proxy.py`
- 에이전트 도구: `backend/app/tools/browser_tools.py` (`builtin.build_registry`가 마지막에 등록)
- 승인 실행: `backend/app/services/approvals.py`의 `browser.*` 핸들러
- 라우터: `backend/app/routers/browser.py`

## 1. 보안 불변식

1. **저장 시 암호화** — 비밀번호·TOTP 시드는 Fernet(`VAULT_ENCRYPTION_KEYS`의 첫 키)으로만
   저장한다. 암호문에는 해당 행의 `site`/`username`이 함께 들어가므로, 다른 행의 암호문을
   복사해 넣으면 복호화가 거부된다.
2. **키 회전** — `VAULT_ENCRYPTION_KEYS`는 쉼표 구분 목록이고 **첫 번째가 primary**다. 새 비밀은
   항상 primary로 암호화하고, 복호화는 목록의 모든 키로 시도한다(`MultiFernet`). 그래서
   `<new>,<old>`로 배포한 뒤 `python scripts/rotate_vault_keys.py`로 기존 행을 다시 암호화하고
   `<old>`를 목록에서 빼는 순서로 무손실 회전한다. 어떤 키로도 열 수 없는 행은 건드리지 않고
   `failed`로 집계한다. 단일 키 형식 `VAULT_ENCRYPTION_KEY`는 마지막 복호화 후보로 계속 지원한다.
3. **카드는 메타데이터만** — `vault_cards`에는 `brand, last4, expiry_month, expiry_year, label,
   cardholder`만 있다(마이그레이션 `0024`가 `card_encrypted`/`cvc_encrypted`를 제거). 전체 카드
   번호(PAN)와 CVC는 API·서비스 어느 경로에서도 받지 않으므로 저장·조회·감사 로그에 남을 수
   없다(PCI DSS 3.2: 승인 후 CVC 보관 금지). 브랜드는 last4에서 유도할 수 없어 클라이언트가
   보내며, 알려진 값(`visa`, `mastercard`, `amex`, `discover`, `jcb`, `unionpay`)만 허용한다.
4. **메타데이터만 노출** — 목록/상세 API와 에이전트 도구 응답은 `id, site, username, label,
   has_totp`(카드는 `brand, last4, expiry, cardholder`)만 반환한다. 복호화 값은
   `vault.secret_for_fill()` 한 곳에서만 만들어지고, 그 값은 `FillSecret.value`(repr 제외)로
   드라이버에만 전달된다. 도구 결과·감사 로그·`tool_calls.args_json`에는 남지 않는다.
5. **HTTPS + 호스트 일치** — `browser_fill_secret`은 현재 페이지가 HTTPS이고, 저장된 로그인의
   `site`와 페이지 호스트가 같을 때만 동작한다. 승인 대기 중 페이지가 이동할 수 있으므로
   **승인 실행 시점에 다시 검사**한다.
6. **SSRF 차단 + DNS 고정** — `validate_url()`이 http/https만 허용하고, 자격 증명이 들어간 URL,
   로컬 이름(`localhost`, `.local`, `.internal`, `metadata.google.internal` 등), 사설·루프백·
   링크로컬·멀티캐스트·예약·CGNAT·메타데이터 주소(169.254.169.254, `fd00:ec2::254`, IPv4-mapped
   IPv6 포함)를 막는다. 처음 주소뿐 아니라 **이동 후 실제 주소**(리다이렉트)와 클릭/입력 후 도착
   주소도 검사한다. 운영자가 `BROWSER_ALLOW_PRIVATE_NETWORKS=1`을 줄 때만 사설망을 허용한다.
   Python이 확인한 주소와 Chromium이 다시 조회한 주소가 달라지는 DNS rebinding(TOCTOU)을 막기
   위해, Chromium은 **루프백 고정 프록시**(`browser_proxy.PinnedProxy`)로만 나간다. 프록시는
   호스트를 **한 번만** 해석해 정책을 통과한 그 주소로만 연결하고, 포트는 80/443/8080/8443만
   허용하며, `--proxy-bypass-list=<-loopback>`·`--disable-quic`·`--host-resolver-rules=MAP *
   ~NOTFOUND`로 우회로를 막는다. 리다이렉트·서브프레임·서브리소스 요청도 같은 프록시를 지난다.
7. **비신뢰 콘텐츠** — `browser_open`/`browser_snapshot`/`browser_resume` 결과는
   `ToolResult(untrusted=True)`로 반환되어 에이전트 루프가 `UNTRUSTED` 래퍼로 감싼다. 출처 라벨은
   `browser:<host>`다.
8. **민감 동작 게이트** — 클릭·입력·금고 값 입력·핸드오프는 모두 `write` 등급이며 사용자 승인
   카드(`/api/approvals`)를 거쳐야 실행된다. 결제성 라벨(결제/구매/송금/checkout 등)은 클릭 결과에
   `risk_hint: "payment"`로 표시한다.
9. **승인 후 대상 고정** — ref는 스냅샷마다 다시 매겨지므로, 승인 카드에 담은 요소의
   이름·태그·링크를 승인 실행 시점에 다시 비교한다. 페이지가 그 사이 바뀌었으면 클릭/입력을
   실행하지 않고 `failed`로 끝내 새 스냅샷을 요구한다.
10. **캡처 시 마스킹** — `fill_secret`은 값을 넣은 `type=password` 필드에 `data-morrow-secret`
    표시를 남긴다. 스크린샷은 모든 비밀번호/표시된 필드를 Playwright `mask`로 덮어 찍고, 페이지가
    "비밀번호 보기"로 필드를 평문(`type=text`)으로 바꾼 상태라면 **캡처를 거부**한다. 스냅샷은
    필드 값을 읽지 않으므로 채운 값이 모델에 전달되지 않는다.

## 2. 승인 흐름

| 도구 | 등급 | 승인 kind | 승인 시 실행 |
| --- | --- | --- | --- |
| `browser_open` | read | – | 세션 생성 + 이동 |
| `browser_snapshot` | read | – | 텍스트/요소(ref) 반환 |
| `browser_click` | write | `browser.click` | `SESSIONS.click()` |
| `browser_type` | write | `browser.type` | `SESSIONS.type_text()` |
| `browser_fill_secret` | write | `browser.fill_secret` | 금고 복호화 → 필드 주입 |
| `browser_request_handover` | write | `browser.handover` | 세션을 `active`로 되돌림 |
| `browser_resume` | read | – | 승인된 핸드오프 확인 후 스냅샷 |
| `browser_close` | write | – (즉시 실행) | 세션 종료 |
| `vault_list_logins` / `vault_list_cards` | read | – | 메타데이터만 반환 |

- `browser_type`은 비밀번호/`hidden` 필드와 비밀번호·카드로 보이는 필드를 거부한다(금고 사용 안내).
- `browser_close`는 외부에 남는 변화가 없고 자원만 정리하므로 카드 없이 즉시 실행한다.
- 승인 요청 payload와 카드 미리보기에는 URL의 **쿼리 문자열을 제거**해 일회용 토큰이 남지 않게 한다.
- 핸드오프: 작업을 멈추고(`handover`) 카드를 만든다 → 사용자가 승인하면 `active`로 복귀 →
  `browser_resume`이 스냅샷을 돌려주고 이어서 작업한다. 승인 전 `resume`은 거부된다.

```
active ──(browser_request_handover)──▶ handover ──(승인: browser.handover)──▶ active
   │                                        ▲
   └──(click/type/fill은 handover에서 거부)──┘
```

## 3. 세션 수명과 제약

- 세션은 **웹 프로세스 메모리**에 있고, DB(`browser_sessions`)에는 메타데이터만 남는다.
  프로세스가 재시작되면 살아 있는 세션은 사라진다(승인 카드는 만료 전까지 남는다).
- 유휴 `BROWSER_SESSION_TTL_SECONDS`(기본 30분) 후 자동 종료되고 DB 행은 `expired`가 된다.
- 사용자당 `BROWSER_MAX_SESSIONS_PER_USER`(기본 3)개까지 열 수 있다.
- 페이지 텍스트는 스냅샷에서 `BROWSER_SNAPSHOT_MAX_CHARS`(기본 8000자)로 잘리고, 요소는
  `BROWSER_SNAPSHOT_MAX_ELEMENTS`(기본 60개)까지만 반환한다.
- 실제 드라이버는 Chromium 1페이지이며 팝업/새 탭은 추적하지 않는다. 다운로드는 받지 않는다.
- 세션마다 루프백 고정 프록시(`PinnedProxy`)를 하나 띄우고 Chromium을 그 프록시 뒤에서만
  실행한다. 프록시가 뜨지 않으면 브라우저를 열지 않는다(이름 해석을 브라우저에 맡기지 않기 위해).
- 스크린샷 GET API는 노출하지 않는다. 내부 캡처 경로를 사용할 때는 비밀번호·카드 입력과
  `data-morrow-secret` 표식이 있는 모든 vault 입력(HTML 필드 유형 무관)을 Playwright `mask`로 가린다
  (`playwright>=1.28` 필요). vault로 채운 원래 비밀번호 필드가 평문 표시로 전환되면 캡처 자체를 거부한다.
- 드라이버 호출은 프로세스 전역 락으로 직렬화된다(단일 테넌트 배포 전제).

## 4. 환경 변수 (`backend/.env.example`)

| 변수 | 기본 | 설명 |
| --- | --- | --- |
| `BROWSER_ENABLED` | `0` | `1`이면 도구·`/api/browser` 활성 |
| `BROWSER_DRIVER` | `playwright` | `playwright` \| `memory`(오프라인 테스트용) |
| `BROWSER_HEADLESS` | `1` | Chromium 헤드리스 |
| `BROWSER_NAV_TIMEOUT` | `30` | 이동 타임아웃(초) |
| `BROWSER_SESSION_TTL_SECONDS` | `1800` | 유휴 만료 |
| `BROWSER_MAX_SESSIONS_PER_USER` | `3` | 사용자당 세션 수 |
| `BROWSER_SNAPSHOT_MAX_CHARS` | `8000` | 스냅샷 텍스트 상한 |
| `BROWSER_SNAPSHOT_MAX_ELEMENTS` | `60` | 스냅샷 요소 상한 |
| `BROWSER_ALLOW_PRIVATE_NETWORKS` | `0` | SSRF 예외(운영자만) |
| `VAULT_ENCRYPTION_KEYS` | (빈 값) | 쉼표 구분 Fernet 키 목록. 첫 키가 primary(암호화), 나머지는 복호화에만 |
| `VAULT_ENCRYPTION_KEY` | (빈 값) | 단일 키 형식(기존 배포 호환, 마지막 복호화 후보) |

키 회전 순서:

```
VAULT_ENCRYPTION_KEYS=<new>,<old>   # 배포 (새 비밀은 new, 기존 비밀은 old로 열림)
cd backend && python scripts/rotate_vault_keys.py --check   # 대상 확인
cd backend && python scripts/rotate_vault_keys.py           # 기존 행 재암호화
VAULT_ENCRYPTION_KEYS=<new>         # 배포 (old 제거)
```

스크립트는 `DATABASE_PATH`가 가리키는 금고를 회전하고, 어떤 키로도 열 수 없는 행은 그대로 두고
`failed`로 집계하며 종료 코드 1을 돌려준다.

Playwright는 **선택 의존성**이다. 테스트/CI는 필요로 하지 않는다.

```
python -m pip install playwright
python -m playwright install chromium
```

## 5. API

```
GET    /api/vault/status
GET    /api/vault/logins
POST   /api/vault/logins            {site, username, password, totp_secret?, label?}
PATCH  /api/vault/logins/{id}       {password?, totp_secret?, label?}   (totp_secret="" 이면 제거)
DELETE /api/vault/logins/{id}
GET    /api/vault/cards
POST   /api/vault/cards             {last4, expiry_month, expiry_year, brand?, label?, cardholder?}
                                    (number/cvc를 보내면 422 — 전체 번호·CVC는 저장하지 않음)
DELETE /api/vault/cards/{id}

GET    /api/browser/status
GET    /api/browser/sessions
POST   /api/browser/sessions        {url}
GET    /api/browser/sessions/{id}
GET    /api/browser/sessions/{id}/snapshot?max_chars=&max_elements=
POST   /api/browser/sessions/{id}/close
```

금고 API는 브라우저 기능과 독립적으로 동작한다(브라우저가 꺼져 있어도 목록은 읽을 수 있다).

## 6. 테스트

```
cd backend
REQUIRE_SQLITE_VEC=1 python -m pytest -q
python -m ruff check --config ruff.toml .
```

추가된 테스트:

- `test_vault.py` — 저장 시 암호화, 메타데이터 전용 응답, 암호문 교차 복사 탐지, 키 부재 503,
  사용자 격리, TOTP RFC 6238 벡터, 카드 메타데이터 전용(전체 번호·CVC 거부), 마이그레이션 `0024`.
- `test_vault_rotation.py` — 키 목록 순서/legacy 단일 키, 구 키로 쓴 암호문 열기, 재암호화와 감사,
  열 수 없는 행 보존, `--check`/사용자 범위, CLI 스크립트 실행.
- `test_browser_session.py` — URL 정책(30여 케이스), 리다이렉트·클릭 후 사설망 차단, 세션 수명/유휴
  만료/상한/사용자 격리, 비밀번호 필드 일반 입력 거부, 금고 값 주입과 미노출, 핸드오프 상태.
- `test_browser_proxy.py` — 정책이 확인한 주소로만 연결, 사설로 해석되는 호스트·루프백 리터럴·
  허용 밖 포트 거부, CONNECT 터널 고정, 종료 후 포트 닫힘, Chromium 실행 인자.
- `test_browser_screenshot.py` — 스크린샷 GET 라우트 미등록, vault 표식 필드 마스킹,
  평문으로 전환된 비밀번호 캡처 거부, 마킹/탐지 스크립트와 헬퍼 우회 방지 정적 검사.
- `test_browser_tools.py` — 도구 등록(opt-in), 승인 전 미실행·승인 후 1회 실행·재승인 멱등,
  거절 시 미실행, 승인 payload/감사/`tool_calls`에 비밀 미기록, 사이트 불일치·비HTTPS·타 사용자
  금고 거부, 핸드오프→승인→resume 흐름, URL 쿼리 토큰 미기록.
- `test_browser_api.py` — 기본 비활성, 세션 수명주기, 400/404/409 응답, 금고 라운드트립과 키 부재,
  카드 메타데이터 검증(PAN/CVC 422), 사용자 격리.

## 7. 후속 과제

- 세션 단위 동의(한 번 승인으로 일정 시간 클릭·입력을 허용)로 승인 카드 수 줄이기.
- 결제 폼 자동 입력: 금고가 PAN/CVC를 보관하지 않으므로, 결제는 사용자가 직접 하거나 별도
  토큰화(결제대행사 위임) 방식이 필요하다.
- 다중 워커 배포 시 세션 저장소 외부화(현재는 프로세스 메모리).
- 팝업/새 탭 추적과 다운로드 정책.
- 프록시가 열지 않는 포트(80/443/8080/8443 밖)를 쓰는 사이트는 열리지 않는다 — 필요하면
  `ALLOWED_TUNNEL_PORTS`를 좁게 늘린다.
