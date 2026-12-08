# P1-5-eval-quality: 합성 골든셋 평가

`backend/`에서 실행합니다. 기본 provider는 항상 네트워크를 쓰지 않는 fake이며, `expected`를 그대로 반환하므로 fake 점수는 모델 품질 지표가 아닙니다. 기본 골든셋은 `core.jsonl` 40개와 `extended.jsonl` 61개, 총 101개의 합성 케이스로 구성됩니다.

```sh
python -m evals.run
python -m evals.run --provider fake --scorer rubric --csv eval-results.csv
```

`--scorer`는 `keyword`(기본값), `rubric`, `judge` 중 하나입니다. `keyword`는 기존 명시적 `checks`를, `rubric`은 케이스별 필수 기준·금지 사항에 대한 정규화된 규칙과 부정 표현 검사를 사용합니다. 도구 호출 규칙은 도구 추적이 없는 이 하네스 경로에서는 건너뜁니다.

문서 QA 케이스는 선택 필드 `checks.expected_citations`에 적힌 합성 인용 ID를 답변에 모두 포함해야 통과합니다. 인용이 필요한 경우 rubric에도 인용 기준을 둘 수 있어 `rubric` scorer에서도 누락이 실패로 처리됩니다.

## 선택적 판정 모델

판정 모델 호출은 `--scorer judge`를 명시하고 설정이 있을 때만 발생합니다. 판정 모델 주소는 저장소에 넣지 말고 평가를 실행하는 셸에서 설정하세요. 설정이 없으면 판정은 건너뛰며, 기본 실행과 CI는 판정 API를 호출하지 않습니다.

```sh
export EVAL_JUDGE_API_BASE="<OpenAI-compatible /v1 URL>"
export EVAL_JUDGE_MODEL="<model identifier>"
export EVAL_JUDGE_KIND=chat                 # chat | systemone
export EVAL_JUDGE_API_KEY="<optional API key>"
export EVAL_TIMEOUT=60
python -m evals.run --provider fake --scorer judge --csv judge-results.csv
```

`EVAL_JUDGE_KIND=chat`은 OpenAI 호환 chat completions 요청을, `systemone`은 SystemOne 응답 형식을 사용합니다. `EVAL_TIMEOUT`은 평가 모델과 판정 모델의 요청 제한 시간입니다. 키·전체 URL·질의/답변 원문은 로그나 CSV에 기록하지 않습니다. 판정 요청 오류·시간 초과·잘못된 응답은 해당 행에만 안전한 오류로 남기고 다음 케이스를 계속 처리합니다.

## 선택적 실모델 평가

실제 답변 모델 호출은 별도 환경을 명시적으로 설정하고 `--provider openai`를 지정했을 때만 시작합니다. 다음 설정은 판정기 설정과 별개입니다.

```sh
export EVAL_API_BASE="<OpenAI-compatible /v1 URL>"
export EVAL_MODEL="<model identifier>"
export EVAL_API_KEY="<optional API key>"
export EVAL_TIMEOUT=60
python -m evals.run --provider openai --scorer rubric --csv model-results.csv
```

실모델·판정 모델 실행과 결과 해석은 사용자 환경에서 별도로 수행합니다. 이 트랙은 앱 동작이나 운영 설정을 변경하지 않습니다.

## 결과와 테스트

CSV는 기존 `id`, `category`, `model`, `provider`, `correct`, `passed`, `reason`, `latency_ms`를 유지하며 `scorer`, `judge_latency_ms`, `keyword_passed`, `rubric_passed`, `judge_passed`를 추가합니다. 콘솔 요약은 선택된 scorer의 결과, 채점기 간 쌍별 일치율, 범주별 점수를 출력합니다. 실제 답변은 CSV에 저장하지 않습니다.

CI 및 기본 fake 경로는 외부 API, 실모델, 실판정 모델, Docker를 호출하지 않습니다. 판정 API 계약은 테스트에서 mock transport로 검증합니다. 합성 케이스는 도구 조합, 도구 불필요, 모호한 질문, 근거 부족, 인젝션 변형을 포함합니다.
