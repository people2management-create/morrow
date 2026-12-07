# J1 판단 모델 벤치마크 하네스

이 패키지는 검색 후보의 관련성 판단 방식을 로컬에서 반복 비교합니다. `app/`을 import하거나 수정하지 않으며 운영 검색·에이전트 경로와 연결되지 않습니다. 합성 코퍼스와 거리 기준선은 즉시 사용할 수 있고, 원격 제공자는 환경 변수가 설정됐을 때만 명시적인 `run` 실행에서 호출됩니다. Cue는 실제 모델·리랭커를 실행하거나 실측하지 않습니다.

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
| `rerank` | `RERANK_API_BASE`; 선택 `RERANK_MODEL`(기본 `bge-reranker-v2-m3`), `RERANK_TIMEOUT` | Jina 호환 `POST /rerank`의 relevance score 임계값 스윕 |
| `llm_yesno` | `JUDGE_LLM_API_BASE`, `JUDGE_LLM_MODEL`; 선택 `JUDGE_LLM_API_KEY`, `JUDGE_LLM_TIMEOUT` | OpenAI 호환 채팅 completion의 `max_tokens=1` 및 top logprobs에서 yes/no 확률 계산 |

### Clef-flash를 tailnet에서 직접 시험할 때

이 단계는 **사용자가 EVO-X2에서 직접** 수행합니다. 현재 llama-server가 로컬 `127.0.0.1:8090`에서 실행 중이라는 전제라면, EVO-X2 터미널에서 tailnet 전용 Serve를 추가할 때의 예시는 다음과 같습니다.

```bash
tailscale serve --bg --https=8444 http://127.0.0.1:8090
```

morrow 작업 머신에서는 아래처럼 사용자 환경에 값을 설정합니다. 실제 주소 대신 placeholder를 그대로 저장하지 마세요.

```bash
export JUDGE_API_BASE="https://<EVO-X2 tailnet 주소>:8444/v1"
export JUDGE_MODEL="clef-flash"
# 필요할 때만 설정
export JUDGE_API_KEY="<선택한 API 키>"
python -m evals.judge_bench run --providers distance,systemone --require
```

공개 Funnel로 노출하지 마세요. 위 명령은 사용 설명일 뿐 Cue가 실행하지 않습니다. 기존 서버 설정·모델·사이드카를 변경하거나 재시작할 필요가 없습니다.

### 리랭커와 Qwen4 yes/no

리랭커는 사용자가 기존 llama.cpp 바이너리와 모델 파일로 **임시** 서버를 띄울 때의 예시입니다. Cue는 설치·다운로드·기동하지 않습니다.

```bash
llama-server --model <bge-reranker-v2-m3 GGUF 경로> --host 127.0.0.1 --port 8083 --reranking
export RERANK_API_BASE="http://127.0.0.1:8083/v1"
export RERANK_MODEL="bge-reranker-v2-m3"
```

Qwen4 yes/no에는 사용자가 제공하는 OpenAI 호환 채팅 API 주소와 모델 이름을 설정합니다.

```bash
export JUDGE_LLM_API_BASE="http://<사용자 로컬 모델 주소>:<포트>/v1"
export JUDGE_LLM_MODEL="<모델 이름>"
```

## 응답 스키마와 보고서 해석

제안서에는 SystemOne 요청 스키마만 있고 EVO-X2의 실제 응답 샘플은 없습니다. 그래서 응답 변환은 `providers.py`의 `parse_response()` 한 함수에 격리했고, 테스트는 mock 계약만 검증합니다. 실제 측정 첫 실행 전에 응답 샘플을 확인해 필요하면 그 함수만 맞추세요. 질문 원문이나 응답 원문은 결과에 기록하지 않습니다.

보고서는 정답 라벨이 있는 exact·paraphrase 질문에서 관련 청크를 하나 이상 유지한 비율(골드 전체 질의가 분모), 무관 질의가 남은 수·청크 수, paraphrase top-1, 점수 coverage, 요청 지연 p50/p95, 오류·타임아웃 수를 보여줍니다. 모든 후보 점수를 평가하지 못한 provider는 불완전으로 표시하고 참고 임계값을 추천하지 않습니다. 전체 골드 질의를 유지하는 설정 중 무관 질의 누수가 가장 적은 방식을 우선하며, 동률이면 지연이 짧고 EVO-X2에 의존하지 않는 쪽을 선호한다는 **참고 규칙**도 표시합니다. 표본이 작으므로 자동 채택이나 운영 설정 변경은 하지 않습니다.
