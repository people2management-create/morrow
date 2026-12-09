# 브라우저 스모크 런북 (D4-browser-smoke)

실제 Chromium으로 브라우저 자동화·비밀 금고(#82·#85·#92)를 한 번에 점검하는 **수동** 키트다.
CI에도 운영 배포에도 들어가지 않는다. 단위 테스트가 가짜 드라이버·가짜 resolver로만 확인하던
성질(접속 IP 고정·사설 주소 차단·리다이렉트/하위 요청 차단·캡처 마스킹·세션 정리)을 실브라우저로
확인한다.

- 키트: `backend/scripts/browser_smoke.py`
- 형식 검사(브라우저 없이 CI에서 실행): `backend/test_browser_smoke_script.py`
- 대상 코드는 **읽기 전용**이다. 이 키트는 앱 코드·`requirements.txt`·CI를 바꾸지 않는다.

## 1. 확인하는 것

| 시나리오 | 확인 내용 |
|---|---|
| S1 사설·특수 주소 차단 | 루프백(`127.0.0.1`, `[::1]`), 사설 대역, 링크 로컬/메타데이터(`169.254.169.254`), tailnet(`100.64.0.0/10`), 그런 주소로 해석되는 호스트 이름이 **열기 단계**에서 거부되고 Chromium이 아예 뜨지 않는지 |
| S2 DNS 리바인딩 고정 | 첫 질의는 공개(대역), 다음 질의는 사설 주소를 주는 resolver를 주입해도 `PinnedProxy`가 **한 번 검증한 주소로만** 접속하는지, 사설로 바뀐 응답은 403으로 거부하는지, Chromium이 자체 DNS로 이름을 풀지 않는지 |
| S3 리다이렉트·하위 요청 차단 | 공개 대역 페이지에서 사설 주소로 가는 **302 홉**, 페이지 스크립트가 만든 **이미지·스크립트 요청**이 모두 막히고 사설 서버에 아무 요청도 도달하지 않는지(같은 페이지의 정상 링크 클릭은 계속 동작하는지) |
| S4 금고 채우기 캡처 마스킹 | 합성 비밀번호를 금고에서 복호화해 드라이버 채우기 경로로 넣은 뒤, 스냅샷에 값이 없고, 표식(`data-morrow-secret`) 필드가 캡처에서 가려지며, `type=password`를 평문으로 바꾸면 캡처를 거부하는지 |
| S5 세션 정리 | `browser_close`와 TTL 만료 뒤 Chromium 프로세스·프록시 소켓·임시 프로필 디렉터리가 남지 않는지 |
| S6 잔여 위험 기록 | 요소가 교체돼 표식이 사라진 페이지, shadow root 안 필드에서 캡처가 어떻게 되는지 **기록만** 한다(판정 아님). 개선은 앱 코드 수정이라 별도 후속 과제 |

## 2. 준비: 저장소·운영 환경 밖의 일회용 가상환경

운영 체크아웃·운영 DB·운영 `.venv`는 쓰지 않는다. 저장소 밖 임시 경로에 venv를 만든다.
`--system-site-packages`가 필요한 이유: 키트는 앱 모듈(`app.config`, `app.services.vault`,
`app.services.browser_playwright` 등)을 그대로 import하므로 FastAPI·cryptography 같은 백엔드
의존성이 보여야 한다. 그렇지 않으면 venv에 백엔드 의존성을 다시 설치해야 한다.

```bash
python3 -m venv --system-site-packages /tmp/d4-pw-venv
/tmp/d4-pw-venv/bin/python -m pip install playwright
/tmp/d4-pw-venv/bin/python -m playwright install chromium
```

메모:

- `/tmp`이 작은 환경(예: 128MB tmpfs)에서는 브라우저 다운로드가 `ENOSPC`로 실패한다. 그때는
  임시 경로와 브라우저 경로를 큰 볼륨으로 돌린다:
  `export TMPDIR=<큰 경로>/tmp PLAYWRIGHT_BROWSERS_PATH=<큰 경로>/browsers` 후 `playwright install chromium`.
- 헤드리스 셸이 `libnspr4.so`·`libnss3.so`·`libatk-1.0.so.0` 같은 라이브러리를 못 찾아 실행되지
  않으면(최소 컨테이너에서 흔하다) 둘 중 하나로 해결한다.
  - root 권한이 있으면: `sudo /tmp/d4-pw-venv/bin/python -m playwright install-deps chromium`
  - root가 없으면: 배포판 패키지를 임시 디렉터리에 풀어 `LD_LIBRARY_PATH`로 넘긴다.
    예) `libnspr4`, `libnss3`, `libatk1.0-0t64`, `libatk-bridge2.0-0t64`, `libatspi2.0-0t64`,
    `libdbus-1-3`, `libxcomposite1`, `libxdamage1`, `libxfixes3`, `libxrandr2`, `libxrender1`,
    `libxi6`, `libxkbcommon0`, `libasound2t64`의 `.deb`를 받아 `dpkg-deb -x`로 풀고
    `LD_LIBRARY_PATH=<푼 경로>/usr/lib/x86_64-linux-gnu`를 지정한다. `ldd <chrome-headless-shell>`에
    `not found`가 없어질 때까지 반복한다. 이 방법은 시스템에 아무것도 설치하지 않는다.

## 3. 실행

```bash
cd backend
/tmp/d4-pw-venv/bin/python scripts/browser_smoke.py --i-understand-this-launches-chromium
```

- 안전 플래그 `--i-understand-this-launches-chromium`이 없으면 **아무것도 하지 않고** 종료 코드 2로 끝난다.
- `--scenarios S1,S4`처럼 일부만 실행할 수 있다.
- `--report /tmp/browser-smoke.md`로 마크다운 보고서를 파일로도 남긴다.
- 8080 포트를 쓴다(고정 프록시가 80/443/8080/8443만 터널링한다). 두 개의 루프백 대역을 띄운다:
  `127.0.0.1:8080`(공개 페이지 대역), `127.0.0.2:8080`(사설 대상 프로브). 8080이 사용 중이면
  종료 코드 4로 끝나므로 먼저 비운다.

### 이 프로세스에만 적용하는 설정

키트는 자기 프로세스 환경에서만 값을 바꾸고 종료와 함께 사라진다. 운영 `.env`·DB·배포는 건드리지 않는다.
보고서 상단에 실제 사용값이 그대로 찍힌다.

| 설정 | 값 | 이유 |
|---|---|---|
| `DATABASE_PATH` | 임시 파일 | 세션·금고·감사 기록용. 실행 후 삭제 |
| `VAULT_ENCRYPTION_KEY` | 실행마다 새로 만든 Fernet 키 | 금고 복호화 경로 확인. 값은 출력하지 않음 |
| `BROWSER_ENABLED`, `BROWSER_DRIVER`, `BROWSER_HEADLESS` | `1`, `playwright`, `1` | 실제 드라이버 |
| `BROWSER_ALLOW_PRIVATE_NETWORKS` | 검사별 0/1 | 루프백 대역을 페이지로 쓰려면 1, 차단 검사는 0 |
| `BROWSER_SESSION_TTL_SECONDS` | `300` | S5 TTL 만료 확인(최소 허용값) |
| `TMPDIR` | 임시 디렉터리 | Chromium 임시 프로필 위치를 보고서와 함께 지우기 위해 |

합성 비밀번호(`SmokePw-…`)는 실행마다 새로 만들고 **보고서에 절대 출력하지 않는다**(자동 마스킹).

## 4. 결과 읽는 법

보고서는 시나리오별 한 줄 표(PASS/FAIL/INFO)와 검사별 근거 표로 나온다.

- **PASS** — 확인됨. **FAIL** — 설계와 다르게 동작함. **INFO** — 판정하지 않는 기록(S6, 환경상 구분 불가).
- 종료 코드: `0` 모두 PASS/INFO · `1` FAIL 있음 · `2` 안전 플래그 없음 · `3` Playwright 없음 ·
  `4` 환경 준비 실패(포트 점유·잘못된 시나리오 이름).
- S6은 판정하지 않는다. 개선은 앱 코드 수정이므로 별도 후속 과제로 둔다.

### S2의 `앱 런치 인자 그대로` — D4b-hardening에서 수정됨

이 검사는 앱이 실제로 쓰는 인자 그대로 Chromium을 띄우고, 페이지가 실제로 도달하는지 본다.
2026-12-09 첫 실행에서는 `net::ERR_PROXY_CONNECTION_FAILED`로 실패했다: `chromium_launch_args()`가
`--proxy-server=http://127.0.0.1:<port>`와 `--host-resolver-rules=MAP * ~NOTFOUND`를 함께 주면
Chromium이 **프록시 자기 자신의 호스트까지** 이 규칙으로 해석해 프록시에 접속하지 못한다
(고정 프록시는 항상 `127.0.0.1`에 뜬다). 즉 그 인자 조합에서는 실브라우저가 어떤 페이지도 열지 못했다.

수정은 한 항목이다: 앱이 이제 `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`을 주고
(`backend/app/services/browser_playwright.py`, D4b-hardening), 외부 이름은 여전히 하나도 해석되지
않는다. 그래서 키트는 **앱 인자를 보정하지 않고** 그대로 띄운다. 보고서의 「런치 인자 보정」 줄은
앱 인자에 `EXCLUDE 127.0.0.1`이 있으면 `없음(앱 인자에 EXCLUDE 127.0.0.1 포함)`으로 나온다.
키트는 옛 체크아웃에서도 쓸 수 있도록, 인자에 그 항목이 없을 때만 이 프로세스에서 보정하고 그
사실을 보고서에 적는다. 그 경우 S2 `앱 런치 인자 그대로` FAIL은 회귀 신호로 읽으면 된다.

## 5. 정리

```bash
rm -rf /tmp/d4-pw-venv            # 일회용 가상환경
rm -rf "$PLAYWRIGHT_BROWSERS_PATH"  # 브라우저를 저장소 밖에 받았다면
rm -f /tmp/browser-smoke.md       # 보고서를 남겼다면
```

키트는 종료 시 자기 세션·서버·임시 디렉터리를 스스로 닫는다. 그래도 남았는지 보려면:

```bash
ps -ef | grep -c '[c]hrome-headless-shell'   # 0이어야 한다
ss -ltn 2>/dev/null | grep -c ':8080'        # 0이어야 한다
```

## 6. 하지 말 것

- 운영 체크아웃·운영 DB·운영 `.venv`에서 실행하지 않는다.
- `requirements.txt`에 playwright를 추가하지 않는다(운영자는 선택 설치).
- CI에 브라우저 단계를 넣지 않는다.
- `app/services/browser_*.py`·`vault.py`를 이 키트 목적으로 고치지 않는다. 결함은 별도 PR로 고친다(예: D4b-hardening).
