# J3 shadow 검토 보고서

- 검토 기간: [YYYY-MM-DD ~ YYYY-MM-DD]
- 데이터 출처: [익명화한 DB 사본 / 합성 오프라인 재생]
- 판단 임계값 기준: [DB 기록값 또는 표본 평가 격자]
- 검토자 메모: [질의·청크 원문, 사용자/문서 식별자, 원본 경로는 기재하지 않음]

> 이 보고서는 shadow에서 기록한 가상 would-drop을 사후 평가합니다. 결과 자체로 enforce 구현이나 활성화를 승인하지 않습니다. enforce는 웨이브 7에서 별도 사용자 결정 사항입니다.

## 감사 이벤트와 모델 호출

- 감사 이벤트 수: {{audit_event_count}}
- 감사 상태 분포:

{{audit_status_table}}

- 감사 성공률 / 시간 초과율: {{audit_success_rate}} / {{audit_timeout_rate}}

- 청크별 상태 분포(지원되는 행만):

{{chunk_status_table}}

- 요청 모양 분포(구 행은 `legacy`):

{{request_shape_table}}

- 판단용 LLM 호출 수: {{llm_call_count}}
- LLM 호출 상태 분포:

{{llm_status_table}}

- LLM 성공률 / 시간 초과율: {{llm_success_rate}} / {{llm_timeout_rate}}
- 감사 이벤트 지연 p50/p95: {{audit_latency_p50}} / {{audit_latency_p95}}
- LLM 호출 지연 p50/p95: {{llm_latency_p50}} / {{llm_latency_p95}}

## 점수와 would-drop 비율

- 관련성 점수 분포: {{score_summary}}
- 기록 임계값 기준 전체 would-drop: {{would_filter_overall}}
- 문서별 would-drop (익명 키만 표시; 문서 매핑이 없는 경우 `unknown`):

{{document_filter_table}}

## 라벨 세트 대비 정밀도·재현율

- 라벨 연결 범위: {{label_coverage}}
- 정답 양성은 `relevant=false`(무관 청크), would-drop은 `score < threshold`로 정의합니다. 임계값과 같으면 keep입니다.
- `TP/FP/FN/TN` 순서이며, 관련 청크 손실은 FP와 같습니다.

{{precision_table}}

## 오프라인 재생 (선택)

실제 검색 로그가 아닌, 제공된 합성 후보 또는 검토용 후보를 judge_client로 재생한 결과입니다. 모델·서비스 호출을 실행했다면 그 실행은 CI와 분리해 별도로 표시합니다.

{{replay_table}}

## 해석과 남은 결정

- [정밀도·재현율 표의 해석; 표본 수와 라벨 커버리지를 함께 기록]
- [이상치·시간 초과·서킷 상태에 대한 검토]
- [운영 shadow를 1–2주 평가했는지 여부: 사용자 확인 필요]
- enforce 구현·활성화 결정: **웨이브 7 사용자 몫 — 이 보고서만으로 활성화하지 않음**
