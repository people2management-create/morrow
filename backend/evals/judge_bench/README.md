# J1 판단 모델 벤치마크 하네스

이 패키지는 검색 후보의 관련성 판단 방식을 로컬에서 반복 비교합니다. `app/`을 import하거나 수정하지 않으며 운영 검색·에이전트 경로와 연결되지 않습니다. 합성 코퍼스와 거리 기준선은 즉시 사용할 수 있고, 원격 제공자는 환경 변수가 설정됐을 때만 명시적인 `run` 실행에서 호출됩니다. CI와 이 트랙의 테스트는 전부 mock을 사용하며 실제 모델·리랭커를 호출하지 않습니다.

## 빠른 오프라인 실행

저장소의 `backend/` 디렉터리에서 실행합니다.

```bash
python -m evals.judge_bench run --providers distance
python -m evals.judge_bench report
```

두 번째 명령은 실행 결과를 `evals/judge_bench/out/results.json`에서 읽어 `evals/judge_bench/out/report.md`를 만듭니다. 산출물 디렉터리는 git에서 무시됩니다. 기본 후보 파일 `evals/judge_bench/candidates.sample.jsonl`은 가상 회사의 합성 한국어 규정·복리후생 문서 30개 청크, 정확 질문 5개, 의역 8개, 무관 8개에서 만들어졌습니다. 이 파일의 거리 값은 **합성 거리**이며 실제 임베딩이나 실측 결과가 아닙니다.

후보를 다시 생성하고 싶다면:

```bash
python -m evals.judge_bench build
python -m evals.judge_bench run \
  --candidates evals/judge_bench/out/candidates.jsonl \
  --providers distance
python -m evals.judge_bench report \
  --candidates evals/judge_bench/out/candidates.jsonl
```

`build`는 임시 SQLite DB와 FTS5 색인을 만들고 후보를 찾은 뒤 DB를 제거합니다. `EMBEDDINGS_API_BASE`가 없으면 가짜 임베딩을 써서 합성 거리를 표시합니다. 변수가 있으면 해당 기존 임베딩 API의 읽기 전용 `/embeddings` 요청을 사용합니다. 이 하네스는 서버를 시작하거나 데이터베이스·운영 파일을 변경하지 않습니다.

## 본인 코퍼스 후보 만들기

실제 문서로 실측하려면 사용자가 직접 로컬에서 실행합니다. 저장소에는 실제 HR 문서나 개인 데이터를 넣지 마세요. `build`는 `--corpus-dir`의 `.txt`와 `.pdf`를 읽고 `--queries`의 JSONL 라벨을 적용합니다. 사용자 코퍼스·질의·후보·결과는 로컬의 무시된 `out/`에 두는 것을 권장합니다.

질의 파일은 한 줄에 JSON 객체 하나이며, `relevant_chunk_ids`와 `partial_chunk_ids`는 코퍼스 파일명 뒤에 `#chunk-0001` 형식을 붙인 chunk ID입니다.

```json
{"id":"q01","query":"질문","query_type":"exact","relevant_chunk_ids":["policy.txt#chunk-0001"],"partial_chunk_ids":[]}
```

지원하는 `query_type`은 `exact`, `paraphrase`, `irrelevant`입니다. exact·paraphrase 질의에는 하나 이상의 `relevant_chunk_ids`가 필요하며, irrelevant 질의에는 이를 지정할 수 없습니다. ID는 실제 코퍼스 chunk와 대조되고 중복·존재하지 않는 ID는 build 단계에서 거부됩니다. 라벨 파일은 평가용으로만 쓰이며 모델 요청에 포함되지 않습니다. 후보 JSONL은 각 질의의 전체 gold ID를 별도 메타데이터로 보존하므로, 관련 청크가 retrieval top-k 밖에 있어도 recall 분모에서 빠지지 않고 miss로 계산됩니다.

## 선택적 제공자 실측

환경 변수가 없으면 선택한 제공자를 **`건너뜀(env 없음)`**으로 기록하고 종료 코드 0으로 마칩니다. `--require`를 추가하면 선택한 제공자 중 하나라도 설정이 없거나 요청 오류·타임아웃이 있거나 모든 후보 점수를 반환하지 못하면 종료 코드 1입니다. 각 run은 후보 JSONL의 SHA-256 지문을 저장하며 report는 다른 후보 파일로 생성된 결과를 거부합니다. 실제 실측 전에는 후보와 라벨을 확인하세요.

| 제공자 | 필요한 환경 변수 | 비교 방법 |
|---|---|---|
| `distance` | 없음 | 합성 또는 임베딩 거리의 임계값 스윕. 1.0을 현재 기준선으로 포함 |
| `systemone` | `JUDGE_API_BASE`; 선택 `JUDGE_MODEL`(기본 `clef-flash`), `JUDGE_API_KEY`, `JUDGE_TIMEOUT` | 청크별 한 요청과 질의별 묶음 요청을 각각 수행. `JUDGE_API_BASE` 예: `https://<EVO-X2 tailnet 주소>:8444/v1` |
| `rerank` | `RERANK_API_BASE`; 선택 `RERANK_MODEL`(기본 `bge-reranker-v2-m3`), `RERANK_TIMEOUT` | llama.cpp 호환 `POST /v1/rerank` 점수로 후보 순위를 비교. origin, `/v1`, 전체 endpoint를 받음 |
| `llm_yesno` | `JUDGE_LLM_API_BASE`, `JUDGE_LLM_MODEL`; 선택 `JUDGE_LLM_API_KEY`, `JUDGE_LLM_TIMEOUT`, `JUDGE_LLM_REASONING_EFFORT`, `JUDGE_LLM_ENABLE_THINKING` | OpenAI 호환 채팅 completion의 `max_tokens=1` 및 top logprobs에서 yes/no 확률 계산. 선택 제어값은 요청에 그대로 전달 |

### Clef-flash 주소 설정

서비스 주소는 운영자가 자신의 `.env`에서 관리합니다. 문서 예시에는 주소 대신 `<EVO-X2 tailnet 주소>`만 사용하며 실제 주소를 저장소에 기록하지 마세요. 이 트랙과 CI는 서비스를 설정·시작·변경하거나 연결하지 않습니다.

```bash
export JUDGE_API_BASE="https://<EVO-X2 tailnet 주소>:8444/v1"
export JUDGE_MODEL="clef-flash"
# 필요할 때만 설정
export JUDGE_API_KEY="<선택한 API 키>"
```

위 값은 사용자가 별도로 실측을 승인하고 직접 실행할 때만 사용합니다. 공개 Funnel로 노출하지 마세요.

### Qwen reasoning 제어와 다른 원격 제공자

Qwen 호환 OpenAI API에서 thinking을 끄려면 제공자가 지원하는 방식에 맞춰 아래 선택 환경 변수 중 하나를 설정할 수 있습니다. 둘 다 비어 있으면 요청 본문은 기존과 동일합니다. 이 값을 사용한 요청은 단위 테스트에서만 mock으로 검증합니다.

```bash
export JUDGE_LLM_REASONING_EFFORT="none"
# 또는
export JUDGE_LLM_ENABLE_THINKING="false"
```

`JUDGE_LLM_REASONING_EFFORT`는 설정한 값을 `reasoning_effort`로 전달하고, `JUDGE_LLM_ENABLE_THINKING`은 `chat_template_kwargs.enable_thinking`으로 전달합니다. 각 서비스 주소는 운영자가 로컬 환경에서 관리합니다. 이 변경은 제공자 호출 로직의 선택 옵션만 추가하며 모델·리랭커나 서버를 설치·시작하지 않습니다.

## 응답 스키마와 보고서 해석

응답 변환은 `providers.py`의 `parse_response()` 한 함수에 격리합니다. Clef의 `answers`와 호환 `decisions`/`results` 응답을 처리하며 테스트는 mock 계약만 검증하고 실제 서비스에는 연결하지 않습니다. 질문 원문이나 응답 원문은 결과에 기록하지 않습니다.

보고서는 정답 라벨이 있는 exact·paraphrase 질문에서 관련 청크를 하나 이상 유지한 비율(골드 전체 질의가 분모), 무관 질의가 남은 수·청크 수, paraphrase top-1, 점수 coverage, 요청 지연 p50/p95, 오류·타임아웃 수를 보여줍니다. 모든 후보 점수를 평가하지 못한 provider는 불완전으로 표시하고 참고 임계값을 추천하지 않습니다. 전체 골드 질의를 유지하는 설정 중 무관 질의 누수가 가장 적은 방식을 우선하며, 동률이면 지연이 짧고 EVO-X2에 의존하지 않는 쪽을 선호한다는 **참고 규칙**도 표시합니다. 표본이 작으므로 자동 채택이나 운영 설정 변경은 하지 않습니다.

## Reranker-eval: 사전 점검과 같은 후보 비교

리랭커가 아직 준비되지 않았으면 먼저 사전 점검을 실행해도 됩니다. `RERANK_API_BASE`가 없을 때는 네트워크 요청 없이 `GGUF 대기`를 표시하고 종료 코드 0으로 끝납니다.

```bash
python -m evals.judge_bench preflight
```

리랭커를 사용자가 준비하고 로컬에서 실행한 뒤 실제 API 경로를 설정하면, 사전 점검은 합성 질의·문서로 **POST 1회만** 보내 응답 형식과 지연을 확인합니다. 데이터 변경이나 모델 다운로드는 하지 않습니다. `RERANK_API_BASE`에는 서버 주소, `/v1`, 또는 전체 `/v1/rerank` 경로를 지정할 수 있습니다. preflight는 형식 오류·연결 실패·HTTP 오류·시간 초과를 원문 응답이나 주소를 노출하지 않고 구분해 안내합니다.

```bash
export RERANK_API_BASE="http://127.0.0.1:8083/v1/rerank"
export RERANK_MODEL="bge-reranker-v2-m3"  # 선택
python -m evals.judge_bench preflight
```

동일 후보 파일에서 거리 기준선, Clef 청크별 점수, 리랭커 점수를 비교하려면 다음 명령을 사용합니다. 기본 평가 깊이는 `k=3`이며 `--k`로 바꿀 수 있습니다.

```bash
python -m evals.judge_bench rerank-eval \
  --candidates evals/judge_bench/candidates.sample.jsonl \
  --k 3
```

기본 결과는 git에서 무시되는 `evals/judge_bench/out/reranker-eval.md`와 `.json`에 저장됩니다. `JUDGE_API_BASE`가 설정되어 있으면 Clef 청크별 비교 요청도 보내고, `RERANK_API_BASE`가 설정되어 있으면 각 질의의 후보를 리랭커에 보냅니다. 따라서 사용자 코퍼스·질의를 외부에 보내도 되는지 확인한 뒤 실행하세요. 기본 샘플은 합성 데이터이며 테스트는 전부 `httpx.MockTransport`로 네트워크 호출을 막습니다.

보고서는 원래 후보 순서의 상위 k개 중 새 순위 상위 k개에 남은 비율, gold 관련 청크의 회수·손실, 무관 청크 누출, nDCG@k·MRR, HTTP 지연과 점수 완전성을 보여줍니다. 점수 임계 후보는 관찰 점수의 분위수 참고표일 뿐 자동 채택되지 않습니다. 하네스는 검색·운영 경로에 연결되지 않으며 GGUF 준비, 실측, 수치 해석 및 채택은 사용자가 수행합니다.
