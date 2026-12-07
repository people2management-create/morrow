from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Iterable


def percentile(values: Iterable[float], p: float) -> float:
    data = sorted(float(v) for v in values)
    if not data:
        return 0.0
    if len(data) == 1:
        return data[0]
    position = (len(data) - 1) * p / 100
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return data[low]
    return data[low] + (data[high] - data[low]) * (position - low)


def summarize(rows: list[dict[str, Any]], latencies: list[float] | None = None, errors: int = 0) -> dict[str, Any]:
    by_query: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_query[str(row["query_id"])].append(row)
    relevant_queries = {qid for qid, group in by_query.items() if any(r.get("relevance_label") == "relevant" for r in group)}
    retained = sum(any(r.get("relevance_label") == "relevant" and r.get("selected") for r in group) for group in by_query.values() if any(r.get("relevance_label") == "relevant" for r in group))
    irrelevant_groups = [group for group in by_query.values() if group and group[0].get("query_type") == "irrelevant"]
    leaking_groups = sum(any(r.get("selected") for r in group) for group in irrelevant_groups)
    leaking_chunks = sum(sum(bool(r.get("selected")) for r in group) for group in irrelevant_groups)
    paraphrase = [group for group in by_query.values() if group and group[0].get("query_type") == "paraphrase"]
    top1 = sum(bool(sorted(group, key=lambda r: float(r.get("score", -1)), reverse=True)[0].get("relevance_label") == "relevant") for group in paraphrase) if paraphrase else 0
    return {"queries": len(by_query), "answer_queries": len(relevant_queries), "relevant_retained": retained, "relevant_recall": retained / len(relevant_queries) if relevant_queries else 0.0,
            "irrelevant_query_leakage": leaking_groups, "irrelevant_chunk_leakage": leaking_chunks,
            "paraphrase_top1": top1 / len(paraphrase) if paraphrase else 0.0, "latency_p50_ms": percentile(latencies or [], 50),
            "latency_p95_ms": percentile(latencies or [], 95), "errors": errors}


def decision_table(summaries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    eligible = [(name, value) for name, value in summaries.items() if value.get("relevant_retained") == value.get("answer_queries")]
    ranked = sorted(eligible, key=lambda item: (item[1].get("irrelevant_query_leakage", 10**9), item[1].get("latency_p95_ms", 10**9), item[0]))
    winner = ranked[0][0] if ranked else None
    return [{"provider": name, "eligible_13_of_13": value.get("relevant_retained") == value.get("answer_queries"),
             "irrelevant_query_leakage": value.get("irrelevant_query_leakage", 0), "latency_p95_ms": value.get("latency_p95_ms", 0),
             "recommended": name == winner} for name, value in summaries.items()]
