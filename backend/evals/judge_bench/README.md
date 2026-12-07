# J1 판단 모델 벤치마크 하네스

이 하네스는 `app/`을 import하지 않고, 저장소에 포함된 가상 회사의 합성 한국어 문서·질의만 사용합니다. CI와 기본 실행은 네트워크, 실 임베딩, 실 판단 모델, 리랭커, 서버를 호출하지 않습니다. 결과는 방향 확인용이며 운영 설정을 바꾸지 않습니다.

## 빠른 오프라인 실행

`backend/`에서 실행합니다.

```bash
python -m evals.judge_bench build
python -m evals.judge_bench run --providers distance --output evals/judge_bench/out/distance.json
python -m evals.judge_bench report --results evals/judge_bench/out/distance.json
```

`build`는 기본으로 합성 거리(`candidates.sample.jsonl`)를 생성합니다. `--corpus-dir`와 `--queries`를 사용한 조직별 후보 생성은 별도 변환기를 통해 만든 `--candidates` JSONL을 넘기는 방식으로 재현할 수 있습니다. 후보 레코드는 `query_id`, `query`, `chunk_id`, `text`, `distance`, `bm25_hit`, `relevance_label`(relevant/partial/irrelevant), `query_type`(exact/paraphrase/irrelevant)를 포함합니다. 생성물 디렉터리 `out/`은 Git에 올리지 않습니다.

## 실측(사용자가 실행)

실측 전에 사용자가 EVO-X2에서 Clef-flash를 tailnet 전용으로 노출해야 합니다. 공개 Funnel은 사용하지 마십시오. 예시는 다음과 같으며, 실제 주소는 자리표시자로 바꿉니다.

```bash
tailscale serve --bg --https=8444 http://127.0.0.1:8090
export JUDGE_API_BASE=https://<EVO-X2 tailnet 주소>:8444/v1
export JUDGE_MODEL=clef-flash
# 선택: export JUDGE_API_KEY=...
python -m evals.judge_bench run --candidates /path/to/candidates.jsonl --providers systemone_batch,systemone_individual --require --output evals/judge_bench/out/systemone.json
```

- SystemOne은 `POST {JUDGE_API_BASE}/systemone`으로 질의당 묶음과 청크별 개별 요청을 비교합니다.
- 리랭커 서버는 사용자가 임시로 llama.cpp `--reranking` 서버를 기동한 뒤 `RERANK_API_BASE`(예: `<reranker 주소>/v1`)와 `RERANK_MODEL`을 설정합니다. 하네스는 `/rerank`에 `{model, query, documents}`를 보냅니다.
- Qwen4 yes/no는 OpenAI 호환 서버에 `JUDGE_LLM_API_BASE`, `JUDGE_LLM_MODEL`을 설정합니다. `max_tokens=1`과 logprobs를 요청합니다.
- 환경 변수가 없으면 각 제공자는 `건너뜀(env 없음)`으로 종료 코드 0을 반환합니다. 필수 실측에서는 `--require`로 누락을 오류로 만들 수 있습니다.

보고서는 정답 청크 유지(필수 13/13), 무관 질의 누수(질의·청크 수), 의역 top-1, p50/p95, 오류·타임아웃을 보여 줍니다. 결정 규칙은 13/13을 유지한 방식 중 누수가 가장 적은 방식, 동률이면 지연이 짧은 방식입니다. 리랭커는 EVO-X2 의존성이 없다는 점을 참고합니다. 표본이 작으므로 최종 채택 전 사용자가 실제 P0-2 후보로 재측정해야 하며, 이 PR은 운영 연결(J3)을 포함하지 않습니다.
