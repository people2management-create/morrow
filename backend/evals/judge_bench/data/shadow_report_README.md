# J3 shadow 리포터 입력 안내

`backend/scripts/judge_shadow_report.py`는 J3 shadow 감사 이벤트와 `llm_calls`를 **SQLite 스냅샷에서 읽기 전용**으로 집계합니다. 이 도구는 운영 서버/API에 연결하지 않고 DB를 생성·마이그레이션·수정하지 않습니다. 운영 데이터를 분석할 때에는 운영 DB가 아닌 사용자가 준비한 안전한 사본을 사용해야 합니다. 이 PR의 테스트는 저장소에 포함된 합성 감사 행만 사용합니다.

## 실행

백엔드 디렉터리에서 실행합니다.

```bash
python scripts/judge_shadow_report.py --db-copy /path/to/scrubbed-copy.sqlite3 \
  --labels evals/judge_bench/data/shadow_labels.sample.jsonl \
  --output shadow-review.md
```

라벨이 없으면 감사 집계만 만들고 정밀도/재현율 표는 생략합니다. 보고서는 `evals/judge_bench/data/shadow_report_template.md`를 채우며 DB 경로, 사용자 ID, 쿼리 해시, 청크 ID, 쿼리/청크 원문은 출력하지 않습니다. 문서별 집계는 `document_chunks`에서 ID만 읽고 문서 ID를 해시한 별칭으로 표시합니다.

## 입력 계약

- 감사 행: `audit_log.action = rag.judge.shadow`; `details_json`의 `mode`는 `shadow`여야 합니다. 최신 행은 `status`, `latency_ms`, `query_sha256_12`, `request_shape`, `scores[{chunk_id, score}]`를 제공할 수 있습니다. J3-perchunk 이전 구 행은 빠진 메타데이터를 `unknown`/`legacy`로 집계합니다.
- 모델 호출: `llm_calls.purpose = rag_judge`; 상태와 `total_ms`만 읽습니다. 오류 원문, 사용자 ID, 모델 입력/출력은 읽지 않습니다.
- 라벨 JSONL: 한 줄마다 `query_sha256_12`(12자리 소문자 hex), `chunk_id`, `relevant`(boolean)를 둡니다. `relevant=false`는 정답상 무관 청크로, 정밀도 계산에서 “버려도 됨” 양성으로 취급합니다. 같은 키는 중복될 수 없습니다.
- 매칭은 `(query_sha256_12, chunk_id)` 기준입니다. 질의 해시가 없는 구 행은 오류 없이 집계되지만 라벨 평가에서는 매칭되지 않습니다. 미라벨 후보와 미사용 라벨 수가 표에 표시됩니다.

## 통계 정의

`would_drop`는 `score < threshold`입니다(점수가 threshold와 같으면 keep). 임계값 `0.3, 0.4, 0.5, 0.6, 0.7`마다 무관 청크를 양성으로 두고 정밀도 `TP/(TP+FP)`, 재현율 `TP/(TP+FN)`, 관련 청크 손실 수(FP)를 계산합니다. 매칭된 라벨만 품질 지표에 포함하고, 전체 점수의 would-filter 비율은 라벨 없이도 계산합니다.

감사 성공률·시간 초과율은 각각 `status=ok`·`status=timeout` 이벤트를 감사 행 전체로 나눈 값입니다. LLM 성공률·시간 초과율은 `llm_calls.purpose=rag_judge` 중 해당 상태의 비율이며, 해당 행이 없으면 `N/A`로 표시됩니다.

## 선택적 오프라인 재생

`--replay-candidates`를 명시하면 JSONL 후보의 `query`, `text`, `chunk_id`, `relevance_label`을 읽고 J3-perchunk의 `app.services.judge_client.judge_chunk`를 호출합니다. 이 모드는 명시적인 별도 실행이며 구성된 판단 서비스에 요청을 보낼 수 있습니다. 이 PR의 CI/테스트는 호출하지 않고, fake judge 함수만 주입해 계산을 확인합니다. J3-perchunk 병합 전에는 해당 모듈이 없어 안전하게 실행이 거부됩니다.

합성 `shadow_labels.sample.jsonl`은 3개 가상 질의 × 3개 가상 청크의 손계산 가능한 표본입니다. 실제 판정 결과나 운영 로그에서 가져온 값은 없습니다.
