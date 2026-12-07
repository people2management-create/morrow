from __future__ import annotations

from typing import Any


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _best_full_recall(evaluation: dict[str, Any]) -> dict[str, Any] | None:
    coverage = evaluation.get("coverage")
    if isinstance(coverage, dict) and not coverage.get("complete", False):
        return None
    eligible = [
        row for row in evaluation.get("sweep", [])
        if row.get("relevant_total", 0) > 0 and row.get("relevant_kept") == row.get("relevant_total")
    ]
    if not eligible:
        return None
    # Of settings that preserve every labeled answer, prefer fewer irrelevant
    # queries/chunks. Latency and EVO-X2 dependency break ties at provider level.
    return min(eligible, key=lambda row: (
        row.get("irrelevant_leaked_queries", 10**9),
        row.get("irrelevant_selected_chunks", 10**9),
        float(row.get("threshold", 0)),
    ))


def render_report(
    *, candidates: list[dict[str, Any]], results: dict[str, Any], evaluations: list[dict[str, Any]],
) -> str:
    query_types: dict[str, set[str]] = {}
    gold_query_ids: set[str] = set()
    for row in candidates:
        query_id = str(row["query_id"])
        query_types.setdefault(query_id, set()).add(str(row["query_type"]))
        gold_ids = row.get("gold_relevant_chunk_ids")
        if (isinstance(gold_ids, list) and gold_ids) or row["relevance_label"] == "relevant":
            gold_query_ids.add(query_id)
    counts = {kind: sum(kind in values for values in query_types.values()) for kind in ("exact", "paraphrase", "irrelevant")}
    gold_total = len(gold_query_ids)
    distance_kind = str(results.get("distance_kind", "unknown"))
    lines = [
        "# 판단 모델 벤치마크 결과",
        "",
        "> 표본이 작아 방향 확인용입니다. 실측은 사용자가 직접 실행하기 전까지 수행되지 않으며, 이 표만으로 운영 채택을 결정하지 않습니다.",
        "",
        "## 데이터",
        "",
        f"- 질의 {len(query_types)}개 (정확 {counts['exact']} · 의역 {counts['paraphrase']} · 무관 {counts['irrelevant']}), 후보 {len(candidates)}개",
        f"- 거리 출처: `{distance_kind}` (`synthetic`이면 가짜 임베딩으로 만든 합성 거리)",
        "- 정답 보존 기준은 라벨이 붙은 exact·paraphrase 관련 후보를 질의별로 최소 하나 유지하는 것입니다.",
        "",
        "## 제공자 요약",
        "",
        "| 제공자 | 상태 | 점수 coverage | 임계값 | 정답 유지 | 무관 질의 누수 | 무관 청크 | 의역 top-1 | 지연 p50/p95 ms | 오류/타임아웃 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    best_options: list[tuple[tuple[Any, ...], str, float]] = []
    for evaluation in evaluations:
        name = str(evaluation.get("name", "unknown"))
        if evaluation.get("status") == "skipped":
            raw_run = next((run for run in results.get("runs", []) if run.get("name") == name), {})
            reason = raw_run.get("skip_reason", "환경변수 없음")
            lines.append(f"| `{name}` | 건너뜀: {reason} | — | — | — | — | — | — | — | — |")
            continue
        coverage = evaluation.get("coverage", {})
        expected_count = int(coverage.get("expected_count", 0))
        missing_count = int(coverage.get("missing_count", 0))
        coverage_text = f"{expected_count - missing_count}/{expected_count}"
        if not coverage.get("complete", False):
            coverage_text += (
                f" (누락 {missing_count}, 중복 {coverage.get('duplicate_count', 0)}, "
                f"추가 {coverage.get('unexpected_count', 0)}, 무효 {coverage.get('invalid_count', 0)})"
            )
        best = _best_full_recall(evaluation)
        if best:
            latency = evaluation.get("latency_p95_ms")
            choice_key = (
                best["irrelevant_leaked_queries"],
                best["irrelevant_selected_chunks"],
                float(latency) if latency is not None else float("inf"),
                bool(evaluation.get("depends_on_evo")),
            )
            best_options.append((choice_key, name, float(best["threshold"])))
            threshold = _fmt(best["threshold"])
            recall = f"{best['relevant_kept']}/{best['relevant_total']}"
            leakage = f"{best['irrelevant_leaked_queries']}/{best['irrelevant_query_count']}"
            chunks = str(best["irrelevant_selected_chunks"])
            top1 = f"{best['paraphrase_top1_hits']}/{best['paraphrase_top1_total']}"
        else:
            threshold = recall = leakage = chunks = top1 = "조건 충족 없음"
        latency_text = f"{_fmt(evaluation.get('latency_p50_ms'))}/{_fmt(evaluation.get('latency_p95_ms'))}"
        error_text = f"{evaluation.get('errors', 0)}/{evaluation.get('timeouts', 0)}"
        status_text = "실행" if coverage.get("complete", False) else "불완전"
        lines.append(f"| `{name}` | {status_text} | {coverage_text} | {threshold} | {recall} | {leakage} | {chunks} | {top1} | {latency_text} | {error_text} |")

    lines.extend([
        "",
        "## 임계값 스윕",
        "",
        "| 제공자 | 임계값 | 정답 유지 | 무관 질의 누수 | 무관 청크 | 의역 top-1 |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for evaluation in evaluations:
        if evaluation.get("status") == "skipped":
            continue
        for row in evaluation.get("sweep", []):
            lines.append(
                f"| `{evaluation.get('name')}` | {_fmt(row['threshold'])} | "
                f"{row['relevant_kept']}/{row['relevant_total']} | "
                f"{row['irrelevant_leaked_queries']}/{row['irrelevant_query_count']} | "
                f"{row['irrelevant_selected_chunks']} | "
                f"{row['paraphrase_top1_hits']}/{row['paraphrase_top1_total']} |"
            )
    lines.extend([
        "",
        "## 참고용 결정 규칙",
        "",
        f"정답이 라벨된 exact·paraphrase 질의 {gold_total}개를 모두 유지하는 설정 중 무관 질의 누수가 가장 적은 방식을 우선합니다. 동률이면 지연이 짧고 EVO-X2 의존이 없는 방식을 우선합니다. 결과는 자동 선택이 아닌 사용자 판단 자료입니다.",
    ])
    if best_options:
        _, name, threshold = min(best_options, key=lambda item: item[0])
        lines.append(f"\n현재 파일의 라벨·점수 기준으로 규칙을 적용한 참고 후보: `{name}` 임계값 `{_fmt(threshold)}`. 실측이 아닌 데이터일 수 있으므로 운영 적용에 사용하지 마세요.")
    lines.extend([
        "",
        "## 제한 사항",
        "",
        "- 거리 제공자는 임계값 기준선입니다. `synthetic` 거리는 실제 임베딩 품질이나 운영 검색 정확도를 뜻하지 않습니다.",
        "- SystemOne 응답은 EVO-X2의 실제 샘플을 아직 검증하지 않았습니다. 어댑터의 `parse_response` 계약 테스트는 mock 응답만 사용합니다.",
        "- 실모델·리랭커 실행은 사용자 환경에서 직접 수행하며, CI는 HTTP mock만 사용합니다.",
        "",
    ])
    return "\n".join(lines)
