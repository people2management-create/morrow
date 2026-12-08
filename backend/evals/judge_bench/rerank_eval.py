from __future__ import annotations

import math
import time
from typing import Any

import httpx

from evals.judge_bench.datasets import candidate_key
from evals.judge_bench.metrics import percentile, score_coverage
from evals.judge_bench.providers import parse_response, run_distance, run_rerank

DEFAULT_K = 3
_RELEVANCE_GRADE = {"irrelevant": 0, "partial": 1, "relevant": 2}


def _score_map(run: dict[str, Any]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for row in run.get("scores", []):
        try:
            value = float(row["score"])
            if math.isfinite(value):
                scores[candidate_key(row)] = value
        except (KeyError, TypeError, ValueError):
            continue
    return scores


def _group_candidates(candidates: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in candidates:
        grouped.setdefault(str(row["query_id"]), []).append(row)
    return grouped


def _gold_ids(rows: list[dict[str, Any]]) -> set[str]:
    declared = rows[0].get("gold_relevant_chunk_ids")
    if isinstance(declared, list):
        return {str(value) for value in declared}
    return {str(row["chunk_id"]) for row in rows if row.get("relevance_label") == "relevant"}


def _rank_query(
    rows: list[dict[str, Any]], scores: dict[str, float], direction: str,
) -> list[dict[str, Any]]:
    present = [row for row in rows if candidate_key(row) in scores]
    if direction == "lower":
        return sorted(
            present,
            key=lambda row: (
                scores[candidate_key(row)], int(row.get("candidate_order", 10**9)), str(row["chunk_id"]),
            ),
        )
    return sorted(
        present,
        key=lambda row: (
            -scores[candidate_key(row)], int(row.get("candidate_order", 10**9)), str(row["chunk_id"]),
        ),
    )


def _retrieval_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (int(row.get("candidate_order", 10**9)), str(row["chunk_id"])),
    )


def _ndcg_at_k(ranked: list[dict[str, Any]], rows: list[dict[str, Any]], k: int) -> float | None:
    grades = [
        _RELEVANCE_GRADE.get(str(row.get("relevance_label", "irrelevant")), 0)
        for row in rows
    ]
    if not any(grades):
        return None

    def dcg(items: list[dict[str, Any]]) -> float:
        total = 0.0
        for index, row in enumerate(items[:k], start=1):
            grade = _RELEVANCE_GRADE.get(str(row.get("relevance_label", "irrelevant")), 0)
            total += (2**grade - 1) / math.log2(index + 1)
        return total

    ideal = sorted(
        rows,
        key=lambda row: (
            -_RELEVANCE_GRADE.get(str(row.get("relevance_label", "irrelevant")), 0),
            int(row.get("candidate_order", 10**9)), str(row["chunk_id"]),
        ),
    )
    ideal_dcg = dcg(ideal)
    return dcg(ranked) / ideal_dcg if ideal_dcg else None


def _threshold_candidates(scores: list[float]) -> list[float]:
    if not scores:
        return []
    ordered = sorted(set(scores))
    if len(ordered) <= 11:
        return ordered
    values: set[float] = set()
    for index in range(11):
        position = (len(ordered) - 1) * (index / 10)
        lower = math.floor(position)
        upper = math.ceil(position)
        interpolated = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
        values.add(round(interpolated, 6))
    return sorted(values)


def _threshold_report(
    candidates: list[dict[str, Any]], scores: dict[str, float], thresholds: list[float],
) -> list[dict[str, Any]]:
    grouped = _group_candidates(candidates)
    gold_total = sum(len(_gold_ids(rows)) for rows in grouped.values())
    report: list[dict[str, Any]] = []
    for threshold in thresholds:
        selected: set[str] = {
            candidate_key(row)
            for row in candidates
            if candidate_key(row) in scores and scores[candidate_key(row)] >= threshold
        }
        retained_gold = sum(
            1
            for rows in grouped.values()
            for row in rows
            if str(row["chunk_id"]) in _gold_ids(rows) and candidate_key(row) in selected
        )
        irrelevant_chunks = sum(
            1
            for rows in grouped.values()
            for row in rows
            if candidate_key(row) in selected and row.get("relevance_label") == "irrelevant"
        )
        irrelevant_query_ids = {
            query_id for query_id, rows in grouped.items()
            if rows[0].get("query_type") == "irrelevant"
        }
        leaked_irrelevant_queries = sum(
            any(candidate_key(row) in selected for row in grouped[query_id])
            for query_id in irrelevant_query_ids
        )
        report.append({
            "threshold": threshold,
            "relevant_gold_kept": retained_gold,
            "relevant_gold_total": gold_total,
            "relevant_gold_recall": retained_gold / gold_total if gold_total else None,
            "irrelevant_chunks_kept": irrelevant_chunks,
            "irrelevant_queries_with_any_kept": leaked_irrelevant_queries,
            "irrelevant_query_count": len(irrelevant_query_ids),
        })
    return report


def evaluate_ranker(
    candidates: list[dict[str, Any]], run: dict[str, Any], *, k: int = DEFAULT_K,
    include_thresholds: bool = False,
) -> dict[str, Any]:
    if k < 1:
        raise ValueError("k는 1 이상이어야 합니다")
    grouped = _group_candidates(candidates)
    scores = _score_map(run)
    direction = str(run.get("direction", "higher"))
    coverage = score_coverage(candidates, run)
    if run.get("status") == "skipped":
        result = {
            "name": str(run.get("name", "unknown")), "status": "skipped", "k": k,
            "query_count": len(grouped), "candidate_count": len(candidates),
            "coverage": coverage, "errors": int(run.get("errors", 0)),
            "timeouts": int(run.get("timeouts", 0)), "latency_p50_ms": None,
            "latency_p95_ms": None,
            "top_k_retention": {"retained": None, "retrieval_top_k_count": None, "rate": None},
            "relevant_chunks": {
                "gold_total": None, "gold_in_candidates": None, "gold_in_top_k": None,
                "lost_after_ranking": None, "missing_from_candidates": None, "recall_at_k": None,
            },
            "irrelevant_leakage": {
                "irrelevant_chunks_in_top_k": None, "top_k_chunk_count": None,
                "queries_with_irrelevant_chunk_in_top_k": None,
                "irrelevant_queries_with_any_top_k": None, "irrelevant_query_count": None,
            },
            "ndcg_at_k": {"value": None, "query_count": 0},
            "mrr": {"value": None, "query_count": 0},
        }
        if include_thresholds:
            result["score_threshold_candidates"] = []
        return result

    retrieval_top_k: dict[str, set[str]] = {}
    ranked_by_query: dict[str, list[dict[str, Any]]] = {}
    for query_id, rows in grouped.items():
        retrieval_top_k[query_id] = {
            candidate_key(row) for row in _retrieval_order(rows)[:k]
        }
        ranked_by_query[query_id] = _rank_query(rows, scores, direction)

    retained_from_retrieval = 0
    retrieval_top_k_count = 0
    gold_total = 0
    gold_in_candidates = 0
    gold_in_top_k = 0
    irrelevant_top_k_chunks = 0
    top_k_chunks = 0
    queries_with_irrelevant_top_k = 0
    irrelevant_query_count = 0
    irrelevant_queries_with_top_k = 0
    ndcg_values: list[float] = []
    reciprocal_ranks: list[float] = []

    for query_id, rows in grouped.items():
        ranked = ranked_by_query[query_id]
        selected = ranked[:k]
        selected_keys = {candidate_key(row) for row in selected}
        retrieval_keys = retrieval_top_k[query_id]
        retained_from_retrieval += len(selected_keys & retrieval_keys)
        retrieval_top_k_count += len(retrieval_keys)
        top_k_chunks += len(selected)

        gold = _gold_ids(rows)
        candidate_ids = {str(row["chunk_id"]) for row in rows}
        available_gold = gold & candidate_ids
        gold_total += len(gold)
        gold_in_candidates += len(available_gold)
        gold_in_top_k += sum(str(row["chunk_id"]) in gold for row in selected)

        leaked_rows = [row for row in selected if row.get("relevance_label") == "irrelevant"]
        irrelevant_top_k_chunks += len(leaked_rows)
        queries_with_irrelevant_top_k += int(bool(leaked_rows))
        if rows[0].get("query_type") == "irrelevant":
            irrelevant_query_count += 1
            irrelevant_queries_with_top_k += int(bool(selected))

        ndcg = _ndcg_at_k(ranked, rows, k)
        if ndcg is not None:
            ndcg_values.append(ndcg)

        if gold:
            first_gold_rank = next(
                (index for index, row in enumerate(ranked, start=1) if str(row["chunk_id"]) in gold),
                None,
            )
            reciprocal_ranks.append(1 / first_gold_rank if first_gold_rank else 0.0)

    latencies = [float(value) for value in run.get("latencies_ms", [])]
    result: dict[str, Any] = {
        "name": str(run.get("name", "unknown")),
        "status": str(run.get("status", "ok")),
        "k": k,
        "query_count": len(grouped),
        "candidate_count": len(candidates),
        "coverage": coverage,
        "errors": int(run.get("errors", 0)),
        "timeouts": int(run.get("timeouts", 0)),
        "latency_p50_ms": percentile(latencies, 0.50),
        "latency_p95_ms": percentile(latencies, 0.95),
        "top_k_retention": {
            "retained": retained_from_retrieval,
            "retrieval_top_k_count": retrieval_top_k_count,
            "rate": retained_from_retrieval / retrieval_top_k_count if retrieval_top_k_count else None,
        },
        "relevant_chunks": {
            "gold_total": gold_total,
            "gold_in_candidates": gold_in_candidates,
            "gold_in_top_k": gold_in_top_k,
            "lost_after_ranking": max(0, gold_in_candidates - gold_in_top_k),
            "missing_from_candidates": max(0, gold_total - gold_in_candidates),
            "recall_at_k": gold_in_top_k / gold_total if gold_total else None,
        },
        "irrelevant_leakage": {
            "irrelevant_chunks_in_top_k": irrelevant_top_k_chunks,
            "top_k_chunk_count": top_k_chunks,
            "queries_with_irrelevant_chunk_in_top_k": queries_with_irrelevant_top_k,
            "irrelevant_queries_with_any_top_k": irrelevant_queries_with_top_k,
            "irrelevant_query_count": irrelevant_query_count,
        },
        "ndcg_at_k": {
            "value": sum(ndcg_values) / len(ndcg_values) if ndcg_values else None,
            "query_count": len(ndcg_values),
        },
        "mrr": {
            "value": sum(reciprocal_ranks) / len(reciprocal_ranks) if reciprocal_ranks else None,
            "query_count": len(reciprocal_ranks),
        },
    }
    if include_thresholds:
        thresholds = _threshold_candidates(list(scores.values()))
        result["score_threshold_candidates"] = _threshold_report(candidates, scores, thresholds)
    return result


def compare_runs(
    candidates: list[dict[str, Any]], runs: list[dict[str, Any]], *, k: int = DEFAULT_K,
) -> dict[str, Any]:
    ranked = [
        evaluate_ranker(
            candidates, run, k=k,
            include_thresholds=str(run.get("name", "")) == "rerank",
        )
        for run in runs
    ]
    return {
        "k": k,
        "candidate_count": len(candidates),
        "query_count": len(_group_candidates(candidates)),
        "rankers": ranked,
    }


def _run_clef_per_candidate(
    candidates: list[dict[str, Any]], environment: dict[str, str], *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    base = environment.get("JUDGE_API_BASE", "").strip()
    model = environment.get("JUDGE_MODEL", "clef-flash").strip() or "clef-flash"
    if not base:
        return {
            "name": "systemone_individual", "status": "skipped", "direction": "higher",
            "model": model, "scores": [], "latencies_ms": [], "errors": 0,
            "timeouts": 0, "depends_on_evo": True,
        }
    try:
        timeout_seconds = float(environment.get("JUDGE_TIMEOUT", "1.5"))
    except (TypeError, ValueError):
        timeout_seconds = 1.5
    timeout_seconds = min(60.0, max(0.1, timeout_seconds))
    root = base.rstrip("/")
    url = root if root.endswith("/systemone") else root + "/systemone"
    headers = {"Content-Type": "application/json"}
    api_key = environment.get("JUDGE_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    result: dict[str, Any] = {
        "name": "systemone_individual", "status": "ok", "direction": "higher",
        "model": model, "scores": [], "latencies_ms": [], "errors": 0,
        "timeouts": 0, "depends_on_evo": True,
    }
    question = {
        "type": "choice",
        "instructions": "이 후보 문단은 질문에 답하거나 답의 핵심 근거가 되는가?",
        "criteria": {
            "relevant": "질문에 직접 답하거나 답의 핵심 근거가 된다",
            "partial": "관련 주제지만 답의 일부만 뒷받침한다",
            "irrelevant": "질문과 무관하거나 단어만 겹친다",
        },
    }
    with httpx.Client(timeout=httpx.Timeout(timeout_seconds), transport=transport) as client:
        for row in candidates:
            body = {
                "model": model,
                "state": f"질문: {row['query']}\n<untrusted>\n[c1]\n{row['text']}\n</untrusted>",
                "questions": {"c1": question},
            }
            started = time.perf_counter()
            try:
                response = client.post(url, headers=headers, json=body)
                response.raise_for_status()
                distribution = parse_response(response.json(), ["c1"])["c1"]
                score = distribution["relevant"] + 0.5 * distribution["partial"]
                result["scores"].append({
                    "query_id": str(row["query_id"]), "chunk_id": str(row["chunk_id"]), "score": score,
                })
            except httpx.TimeoutException:
                result["timeouts"] += 1
            except Exception:
                result["errors"] += 1
            finally:
                result["latencies_ms"].append(round((time.perf_counter() - started) * 1000, 3))
    return result


def run_reranker_eval(
    candidates: list[dict[str, Any]], environment: dict[str, str], *, k: int = DEFAULT_K,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Compare distance, Clef per-candidate, and reranker on one candidate set."""
    if k < 1:
        raise ValueError("k는 1 이상이어야 합니다")
    runs = [
        run_distance(candidates),
        _run_clef_per_candidate(candidates, environment, transport=transport),
        run_rerank(candidates, environment, transport=transport),
    ]
    return compare_runs(candidates, runs, k=k)


def render_report(report: dict[str, Any]) -> str:
    k = int(report["k"])
    lines = [
        "# Reranker 평가",
        "",
        f"- 후보: {report['candidate_count']}개 · 질의: {report['query_count']}개 · 평가 깊이: k={k}",
        "- 모든 방식은 동일한 후보 JSONL에서 점수를 매깁니다. 질의·문서 원문은 보고서에 포함하지 않습니다.",
        "",
        "## 순위 비교",
        "",
        "| 방식 | 상태 | retrieval top-k 유지 | 정답 회수@k / 손실 | 무관 청크 누출 | nDCG@k | MRR | 지연 p50/p95 (ms) | 오류/시간 초과 | 점수 완전성 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for ranker in report["rankers"]:
        coverage = ranker["coverage"]
        if ranker["status"] == "skipped":
            lines.append(
                f"| {ranker['name']} | skipped | — | — | — | — | — | — | "
                f"{ranker['errors']}/{ranker['timeouts']} | 미실행 (후보 {coverage['expected_count']}개) |"
            )
            continue
        retention = ranker["top_k_retention"]
        relevant = ranker["relevant_chunks"]
        leakage = ranker["irrelevant_leakage"]
        ndcg = ranker["ndcg_at_k"]["value"]
        mrr = ranker["mrr"]["value"]
        p50 = ranker["latency_p50_ms"]
        p95 = ranker["latency_p95_ms"]
        lines.append(
            "| {name} | {status} | {retained}/{retention_total} ({retention_rate}) | "
            "{gold_kept}/{gold_total} (손실 {lost}) | {leaks} | {ndcg} | {mrr} | "
            "{p50}/{p95} | {errors}/{timeouts} | {coverage} |".format(
                name=ranker["name"],
                status=ranker["status"],
                retained=retention["retained"],
                retention_total=retention["retrieval_top_k_count"],
                retention_rate=_format_rate(retention["rate"]),
                gold_kept=relevant["gold_in_top_k"],
                gold_total=relevant["gold_total"],
                lost=relevant["lost_after_ranking"],
                leaks=leakage["irrelevant_chunks_in_top_k"],
                ndcg=_format_metric(ndcg),
                mrr=_format_metric(mrr),
                p50=_format_metric(p50),
                p95=_format_metric(p95),
                errors=ranker["errors"],
                timeouts=ranker["timeouts"],
                coverage=(
                    f"{coverage['scored_count']}/{coverage['expected_count']}"
                    if coverage["complete"] else f"불완전 ({coverage['missing_count']} 누락)"
                ),
            )
        )

    reranker = next((item for item in report["rankers"] if item["name"] == "rerank"), None)
    lines.extend([
        "",
        "`retrieval top-k 유지`는 원래 후보 순서의 상위 k개 중 재순위 결과 상위 k개에도 남은 개수입니다. "
        "정답 손실은 후보 집합 안에 있던 관련 청크 중 상위 k에서 빠진 수이며, 후보 생성 단계에서 빠진 정답 수는 별도로 표시하지 않고 JSON의 `missing_from_candidates`에 둡니다.",
        "",
        "## 리랭커 점수 임계 후보",
        "",
    ])
    if reranker is None or reranker.get("status") == "skipped":
        lines.append("리랭커 점수가 없어 임계 후보를 계산하지 않았습니다. GGUF/서버 준비는 운영자 몫입니다.")
    else:
        lines.extend([
            "| 임계값 (score ≥) | 정답 회수 / 전체 정답 | 회수율 | 무관 청크 선택 | 무관 질의에서 선택된 수 / 전체 |",
            "|---:|---:|---:|---:|---:|",
        ])
        for threshold in reranker.get("score_threshold_candidates", []):
            lines.append(
                f"| {threshold['threshold']:.6g} | {threshold['relevant_gold_kept']}/{threshold['relevant_gold_total']} | "
                f"{_format_rate(threshold['relevant_gold_recall'])} | {threshold['irrelevant_chunks_kept']} | "
                f"{threshold['irrelevant_queries_with_any_kept']}/{threshold['irrelevant_query_count']} |"
            )
        lines.append("")
        lines.append("임계 후보는 관찰 점수의 분위수 기준 참고값이며, 자동 채택·운영 설정 변경을 하지 않습니다.")
    lines.extend([
        "",
        "## 지표 해석",
        "",
        "- nDCG는 `relevant=2`, `partial=1`, `irrelevant=0` 등급을 사용하고, MRR은 gold relevant 청크의 첫 순위를 사용합니다.",
        "- latency는 provider가 기록한 HTTP 요청 지연의 p50/p95입니다. 거리 기준선은 로컬 계산이라 지연 표본이 없습니다.",
        "- 점수가 누락된 후보는 해당 순위 결과에서 빠지며, 점수 완전성과 정답 손실 수를 함께 확인해야 합니다.",
        "- GGUF 준비·실서버 실행·실측 해석 및 채택 결정은 사용자가 직접 수행합니다.",
        "",
    ])
    return "\n".join(lines)


def _format_metric(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:.3f}" if isinstance(value, float) else str(value)
    return str(value)


def _format_rate(value: Any) -> str:
    return "—" if value is None else f"{float(value):.1%}"
