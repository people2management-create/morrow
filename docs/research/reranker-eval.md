# Reranker-eval 운영자 안내

이 문서는 나중에 운영자가 GGUF 리랭커를 별도로 준비했을 때 평가 하네스를 사용하는 절차입니다. 이 PR은 모델 파일을 제공·다운로드하지 않고, 서비스를 시작하거나 운영 검색에 연결하지 않습니다. 평가 실행과 결과 해석·채택은 사용자가 직접 합니다.

## 준비할 모델과 로컬 엔드포인트

평가 대상은 다국어 문서 재순위화를 위한 **BAAI/bge-reranker-v2-m3에 대응하는 llama.cpp 호환 GGUF**입니다. 양자화본 선택과 실제 호환성 확인은 GGUF를 준비하는 운영자 몫입니다. 바이너리는 저장소나 평가 결과에 넣지 않습니다.

운영자가 GGUF 파일을 준비하고 자신의 llama.cpp 환경에서 `llama-server --reranking`을 직접 실행할 때는 예를 들어 로컬 포트 `8083`을 사용할 수 있습니다. 아래의 모델 경로는 설명용 자리표시자입니다.

```bash
llama-server -m <LOCAL_GGUF_PATH> --reranking --host 127.0.0.1 --port 8083
```

이 안내는 실행을 자동화하거나 서비스에 설치하지 않습니다. 네트워크 공개 범위·리소스 사용량·모델 적재 가능성을 운영자가 먼저 검토하세요. 이 평가는 앱 설정, `AGENT_MODE`, 사이드카, 배포 구성을 변경하지 않습니다.

## 먼저 하는 읽기 전용 사전 점검

`backend/`에서 로컬 주소를 환경 변수로 지정한 뒤 사전 점검을 실행합니다. 서버 주소는 저장소에 기록하지 마세요.

```bash
export RERANK_API_BASE="http://127.0.0.1:8083/v1/rerank"
export RERANK_MODEL="bge-reranker-v2-m3"
python -m evals.judge_bench preflight
```

`RERANK_API_BASE`는 서버 origin, `/v1` 기본 경로, 또는 전체 `/v1/rerank` 경로를 받을 수 있습니다. 사전 점검은 고정된 합성 질의·문서로 endpoint에 **POST 한 번**만 보내고 HTTP 성공, `results` 배열, 0부터 시작하는 `index`, 유한한 `relevance_score`, 응답 지연을 확인합니다. 저장·삭제·검색 API는 호출하지 않습니다. 환경 변수가 없으면 아무 요청 없이 `GGUF 대기`를 출력하고 종료 코드 0으로 끝납니다. 오류 메시지는 주소, 응답 본문, 인증값을 출력하지 않습니다.

## 동일 후보에서 비교 실행

먼저 확인한 합성 후보로 하네스를 익히거나, 실제 측정이 승인된 별도 로컬 후보 파일로 실행합니다.

```bash
python -m evals.judge_bench rerank-eval \
  --candidates evals/judge_bench/candidates.sample.jsonl \
  --k 3
```

한 후보 파일을 거리 기준선, **Clef 청크별** 점수, 리랭커 점수에 공통으로 사용합니다. `JUDGE_API_BASE`가 설정되어 있으면 Clef 청크별 요청, `RERANK_API_BASE`가 설정되어 있으면 질의별 리랭커 요청을 보냅니다. 모델 서비스에 보낼 수 있는 합성 데이터나 사용자가 검토한 데이터를 지정하고, 민감한 질의·답변·문서를 저장소에 넣지 마세요. CI에서는 모든 제공자 호출이 fake/mock이며 실제 서비스에 접속하지 않습니다.

기본 출력은 `evals/judge_bench/out/reranker-eval.md`와 `.json`입니다. 점수 파일은 모델 응답의 원문이나 질의·문서 텍스트를 포함하지 않습니다. 입력 후보 파일은 평가용 원문을 포함할 수 있으므로 저장소에 추가하지 말고, 로컬에서 안전하게 관리하세요.

## 결과 읽기

보고서에는 retrieval 후보의 기존 순위와 비교한 상위 k 유지율, gold 관련 청크의 상위 k 회수·손실, 무관 청크 누출, nDCG@k, MRR, HTTP 지연 p50/p95, 점수 coverage를 함께 표시합니다. nDCG는 `relevant=2`, `partial=1`, `irrelevant=0`으로 계산하고 MRR은 gold relevant 청크의 첫 순위를 사용합니다. retrieval 후보 안에 없는 정답은 후보 생성 손실로 별도 집계합니다.

리랭커 점수 임계 후보 표는 관찰 점수의 범위/분위수를 보여주는 **검토용 데이터**입니다. 점수 범위가 확률이라고 가정하지 않으며, 임계값을 자동 선택하거나 검색 결과를 필터링하지 않습니다. 표본 라벨과 실측의 한계를 검토한 뒤 채택 여부는 사용자가 결정해야 합니다. 하네스 구현만으로 GGUF 측정이나 운영 적합성이 검증된 것은 아닙니다.
