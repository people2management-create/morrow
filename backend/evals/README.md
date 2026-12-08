# P1-5-real: 합성 골든셋 평가

`backend/`에서 실행합니다. 기본 provider는 항상 네트워크를 쓰지 않는 fake이며, fake가 `expected`를 그대로 반환하므로 그 정확도는 의미가 없습니다.

```sh
python -m evals.run                         # 기본 fake
python -m evals.run --provider fake --csv eval-results.csv
```

실모델 호출은 명시적으로 `--provider openai`를 선택했을 때만 시작합니다. 먼저 평가를 실행하는 셸에 다음 환경 변수를 설정하세요. `EVAL_API_BASE`는 OpenAI 호환 API의 `/v1` 기본 경로여야 하며, 이 저장소에는 운영 주소나 호스트명을 넣지 않습니다.

```sh
export EVAL_API_BASE="<OpenAI-compatible /v1 URL>"
export EVAL_MODEL="<model identifier>"
export EVAL_API_KEY="<optional API key>"
export EVAL_TIMEOUT=60
python -m evals.run --provider openai --csv eval-results.csv
```

`EVAL_API_KEY`는 선택값이며 요청 헤더에만 사용됩니다. 키, 전체 엔드포인트 URL, 모델 응답 본문은 로그나 CSV에 기록하지 않습니다. CSV에는 케이스·provider·통과 여부·실패 사유·측정 지연만 기록됩니다. 케이스별 HTTP 오류, 빈 응답, 네트워크 오류와 시간 초과는 그 케이스만 실패로 남기고 다음 케이스를 계속 평가합니다.

골든셋 40개는 합성 질의뿐이며 `checks` 필드의 `contains`, `contains_any`, `not_contains`, `tool`, `no_write` 규칙으로 채점합니다. 한국어 공백·문장부호·유니코드 변형은 비교 전에 정규화합니다. `tool`과 `no_write`는 도구 호출 기록이 제공된 tool mode에서만 평가됩니다. 현재 P1-5-real CLI는 도구 없이 직접 답변을 요청하므로 쓰기 동작을 실행하지 않으며, 앱 모드·운영 연결은 이 범위에 포함하지 않습니다.

CI와 기본 실행은 계속 fake만 사용합니다. 실모델 실행·결과 해석은 사용자가 별도 환경에서 수행하며, 이 평가 경로는 판단 모델·리랭커 호출 기능이 아닙니다.
