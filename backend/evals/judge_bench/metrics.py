from __future__ import annotations

import math
from collections import Counter
from typing import Any

from evals.judge_bench.datasets import candidate_key

DISTANCE_THRESHOLDS = [0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.6, 2.0]
PROBABILITY_THRESHOLDS = [round(index / 10, 1) for index in range(11)]


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _scores(run: dict[str, Any]) -> dict[str, float]:
    output: dict[str, float] = {}
    for row in run.get("scores", []):
        try:
            score = float(row["score"])
            if math.isfinite(score):
                output[candidate_key(row)] = score
        except (KeyError, TypeError, ValueError):
            continue
    return output


def score_coverage(candidates: list[dict[str, Any]], run: dict[str, Any]) -> dict[str, Any]:
    expected = [candidate_key(row) for row in candidates]
    expected_set = set(expected)
    raw_scores = run.get("scores", [])
    invalid = 0
    actual: list[str] = []
    if not isinstance(raw_scores, list):
        raw_scores = []
        invalid = 1
    for row in raw_scores:
        if not isinstance(row, dict):
            invalid += 1
            continue
        try:
            key = candidate_key(row)
            score = float(row["score"])
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        if not math.isfinite(score):
            invalid += 1
            continue
        actual.append(key)
    counts = Counter(actual)
    missing = len(expected_set - set(counts))
    unexpected = len(set(counts) - expected_set)
    duplicates = sum(count - 1 for count in counts.values() if count > 1)
    invalid += len(expected) - len(expected_set)
    complete = not missing and not unexpected and not duplicates and not invalid
    return {
        "expected_count": len(expected),
        "scored_count": len(actual),
        "missing_count": missing,
        "unexpected_count": unexpected,
        "duplicate_count": duplicates,
        "invalid_count": invalid,
        "complete": complete,
    }


def thresholds_for(run: dict[str, Any]) -> list[float]:
    name = str(run.get("name", ""))
    if name == "distance":
        return DISTANCE_THRESHOLDS.copy()
    if name.startswith("systemone") or name == "llm_yesno":
        return PROBABILITY_THRESHOLDS.copy()
    observed = sorted(set(_scores(run).values()))
    if not observed:
        return []
    # Reranker scores are not guaranteed to be probabilities. Use deterministic
    # observed quantiles rather than assuming a 0..1 score range.
    points = []
    for index in range(9):
        fraction = index / 8
        position = (len(observed) - 1) * fraction
        lower = math.floor(position)
        upper = math.ceil(position)
        value = observed[lower] + (observed[upper] - observed[lower]) * (position - lower)
        points.append(round(value, 6))
    return sorted(set(points))


def evaluate_run(candidates: list[dict[str, Any]], run: dict[str, Any]) -> dict[str, Any]:
    score_map = _scores(run)
    coverage = score_coverage(candidates, run)
    direction = str(run.get("direction", "higher"))
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in candidates:
        grouped.setdefault(str(row["query_id"]), []).append(row)

    def has_relevant_gold(rows: list[dict[str, Any]]) -> bool:
        gold_ids = rows[0].get("gold_relevant_chunk_ids")
        if isinstance(gold_ids, list):
            return bool(gold_ids)
        return any(row["relevance_label"] == "relevant" for row in rows)

    relevant_query_ids = {
        query_id for query_id, rows in grouped.items()
        if rows[0]["query_type"] in {"exact", "paraphrase"}
        and has_relevant_gold(rows)
    }
    irrelevant_query_ids = {
        query_id for query_id, rows in grouped.items()
        if rows[0]["query_type"] == "irrelevant"
    }
    paraphrase_query_ids = {
        query_id for query_id, rows in grouped.items()
        if rows[0]["query_type"] == "paraphrase"
        and has_relevant_gold(rows)
    }
    paraphrase_top1_hits = 0
    paraphrase_ranked = 0
    for query_id in paraphrase_query_ids:
        present = [row for row in grouped[query_id] if candidate_key(row) in score_map]
        if not present:
            continue
        paraphrase_ranked += 1
        if direction == "lower":
            top = min(present, key=lambda row: (score_map[candidate_key(row)], int(row.get("candidate_order", 10**9))))
        else:
            top = max(present, key=lambda row: (score_map[candidate_key(row)], -int(row.get("candidate_order", 10**9))))
        paraphrase_top1_hits += int(top["relevance_label"] == "relevant")

    thresholds = thresholds_for(run)
    sweep: list[dict[str, Any]] = []
    for threshold in thresholds:
        selected: set[str] = set()
        selected_by_query: dict[str, list[dict[str, Any]]] = {}
        for query_id, rows in grouped.items():
            for row in rows:
                key = candidate_key(row)
                if key not in score_map:
                    continue
                score = score_map[key]
                keep = score <= threshold if direction == "lower" else score >= threshold
                if keep:
                    selected.add(key)
                    selected_by_query.setdefault(query_id, []).append(row)
        retained = {
            query_id for query_id in relevant_query_ids
            if any(
                row["relevance_label"] == "relevant" and candidate_key(row) in selected
                for row in grouped[query_id]
            )
        }
        leaked_queries = {
            query_id for query_id in irrelevant_query_ids if selected_by_query.get(query_id)
        }
        leaked_chunks = sum(len(selected_by_query.get(query_id, [])) for query_id in irrelevant_query_ids)
        sweep.append({
            "threshold": threshold,
            "relevant_kept": len(retained),
            "relevant_total": len(relevant_query_ids),
            "irrelevant_leaked_queries": len(leaked_queries),
            "irrelevant_query_count": len(irrelevant_query_ids),
            "irrelevant_selected_chunks": leaked_chunks,
            "paraphrase_top1_hits": paraphrase_top1_hits,
            "paraphrase_top1_total": paraphrase_ranked,
        })

    latency_values = [float(value) for value in run.get("latencies_ms", [])]
    return {
        "name": run.get("name"),
        "status": run.get("status", "ok"),
        "direction": direction,
        "depends_on_evo": bool(run.get("depends_on_evo", False)),
        "model": run.get("model"),
        "errors": int(run.get("errors", 0)),
        "timeouts": int(run.get("timeouts", 0)),
        "coverage": coverage,
        "latency_p50_ms": percentile(latency_values, 0.50),
        "latency_p95_ms": percentile(latency_values, 0.95),
        "sweep": sweep,
    }
