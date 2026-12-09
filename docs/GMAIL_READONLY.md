# Gmail 읽기 전용 도구 (D8-gmail-read)

에이전트가 **자기 사용자의 Gmail을 검색하고 한 통을 읽는** 기능입니다. 범위는
`https://www.googleapis.com/auth/gmail.readonly` **하나**이고, 보내기·수정·삭제·휴지통·
라벨 변경·초안 작성은 코드에도 없습니다. 기본값은 꺼짐(`GOOGLE_SCOPES_GMAIL=0`)이며,
꺼져 있으면 OAuth 요청 범위도 도구 목록도 지금과 똑같습니다.

## 무엇이 생기나

| 도구 | 위험 등급 | 반환 |
|---|---|---|
| `search_gmail(query, max_results≤10)` | read | 메시지 ID, 제목, 보낸 사람, 날짜, 짧은 미리보기(160자) |
| `read_gmail_message(message_id)` | read | 제목·보낸 사람·날짜·본문 텍스트, 첨부 **이름·크기만** |

- HTML 본문은 태그를 제거한 텍스트로 바꾸고 `GMAIL_MAX_BODY_CHARS`(기본 20000자)에서
  자릅니다. 첨부 파일 본문은 내려받지 않습니다.
- 모든 메일 문자열은 `<untrusted source="email">` 블록으로 감싸 모델에 전달합니다.
  메일 본문은 가장 강한 프롬프트 인젝션 경로이므로 지시가 아니라 데이터로만 다룹니다.
- 감사 로그는 `gmail.search`(결과 개수·메시지 ID의 SHA-256)와 `gmail.read`(메시지 ID
  해시·본문 길이·첨부 개수)만 남깁니다. 검색어·제목·주소·본문은 남기지 않습니다.
- 사용자별 분당 30회 제한이 있고, 초과하면 `rate_limited` 오류를 돌려줍니다.
  401/403/429는 `auth_expired`·`permission_denied`·`rate_limited` 같은 구조화 오류로
  안내합니다.

## 환경 변수

| 변수 | 기본값 | 설명 |
|---|---|---|
| `GOOGLE_SCOPES_GMAIL` | `0` | `1`이면 Google 연결에 `gmail.readonly`를 **하나만** 더하고 도구를 등록합니다. |
| `GMAIL_MAX_BODY_CHARS` | `20000` | 모델에 전달하는 본문 최대 글자 수(500–100000). |
| `GMAIL_MAX_RESULTS` | `10` | 검색 결과 기본값·상한(1–25). 도구는 요청당 최대 10건을 요청합니다. |

기존 Google OAuth 설정(`GOOGLE_CLIENT_ID`·`GOOGLE_CLIENT_SECRET`·`GOOGLE_REDIRECT_URI`·
`GOOGLE_TOKEN_ENCRYPTION_KEY`)을 그대로 씁니다. 토큰 암호화도 기존
`app/services/google_oauth.py` 방식 그대로입니다. 스키마 변경은 없습니다
(`google_tokens`, `integrations.scopes_json`으로 충분).

## 준비 절차 (운영자·사용자)

1. Google Cloud Console → **API 및 서비스 → OAuth 동의 화면 → 데이터 액세스**에서
   `.../auth/gmail.readonly` 범위를 추가합니다. (게시 상태가 「테스트」면 테스트 사용자에
   본인 계정이 있어야 합니다.)
2. 서버 환경에 `GOOGLE_SCOPES_GMAIL=1`을 넣고 재시작합니다.
3. 앱 **설정 › 연동**에서 Google 연결을 **해제했다가 다시 연결**합니다. 기존 연결은
   캘린더 범위만 동의했으므로 Gmail 권한이 없습니다. 다시 연결하지 않으면 도구는
   「Gmail 읽기 권한이 없습니다. 설정 › 연동에서 다시 연결하세요」를 돌려줍니다.
4. 다시 연결한 뒤 에이전트에게 메일 검색을 시켜 확인합니다. 확인 후 `AGENT_MODE=auto`가
   켜져 있어야 도구가 실제로 호출됩니다.

> 토큰 갱신 주의: Google OAuth 앱이 **「테스트」 게시 상태**이면 갱신 토큰이 **7일 뒤
> 만료**됩니다. 그 뒤에는 `read_gmail_message`/`search_gmail`이 `auth_expired`로
> 안내하며, 설정 › 연동에서 다시 연결해야 합니다. 오래 쓰려면 앱을 「프로덕션」으로
> 게시합니다(민감 범위 검증 절차가 필요할 수 있음).

## 되돌리기

- **기능 끄기:** `GOOGLE_SCOPES_GMAIL=0`으로 바꾸고 재시작합니다. 도구가 목록에서
  사라지고 이후 연결 요청에도 Gmail 범위가 포함되지 않습니다.
- **부여한 권한 회수:** Google 계정 → 보안 → 「서드 파티 앱 및 서비스」에서 해당 앱의
  액세스를 삭제하거나, 앱의 설정 › 연동에서 Google 연결을 해제합니다(해제 시 저장된
  토큰을 지우고 Google에 폐기를 요청). 이미 받은 메일 내용은 앱 DB에 저장하지
  않으므로 남는 사본은 대화 기록·감사 로그뿐이며, 감사 로그에는 내용이 없습니다.
- 캘린더 기능은 Gmail 범위와 무관하게 그대로 동작합니다.

## 테스트

`backend/test_gmail_read.py`가 `httpx.MockTransport`로 가짜 Gmail API만 사용합니다
(실제 Google API 호출 없음). 플래그 0/1의 범위·도구 목록, 비신뢰 감싸기, 본문·결과
상한, 범위 없는 토큰 안내, 401/403/429 구조화 오류, 감사에 내용이 없음, 보내기·수정
함수가 없음을 정적으로 검사합니다.
