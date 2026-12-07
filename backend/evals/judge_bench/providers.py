from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx


class ProviderUnavailable(RuntimeError):
    pass


@dataclass
class ProviderResult:
    provider: str
    rows: list[dict[str, Any]]
    latency_ms: list[float]
    errors: int = 0
    skipped: bool = False
    message: str = ""


def _timeout(name: str = "JUDGE_TIMEOUT") -> float:
    try:
        return max(0.01, float(os.getenv(name, "1.5")))
    except ValueError:
        return 1.5


def _post(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: float = 1.5) -> dict[str, Any]:
    response = httpx.post(url, json=payload, headers=headers or {}, timeout=httpx.Timeout(timeout))
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise ValueError("provider response must be an object")
    return value


def parse_response(payload: dict[str, Any]) -> dict[str, float]:
    """Normalize the observed SystemOne variants to choice -> probability."""
    decisions = payload.get("decisions", payload.get("results", payload.get("choices", {})))
    if isinstance(decisions, list):
        decisions = decisions[0] if decisions else {}
    if not isinstance(decisions, dict):
        return {}
    probabilities = decisions.get("probabilities", decisions.get("probs", decisions))
    if not isinstance(probabilities, dict):
        return {}
    result: dict[str, float] = {}
    for key, value in probabilities.items():
        if isinstance(value, dict):
            value = value.get("probability", value.get("prob", value.get("p")))
        try:
            result[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return result


def _configured(env: str, require: bool) -> str | None:
    base = os.getenv(env)
    if base:
        return base.rstrip("/")
    if require:
        raise ProviderUnavailable(f"{env} 없음(env 없음)")
    return None


def distance_provider(candidates: list[dict[str, Any]], threshold: float = 1.0) -> ProviderResult:
    start = time.perf_counter()
    rows = [dict(row, selected=float(row.get("distance", 999.0)) <= threshold, score=max(0.0, 1.0 - float(row.get("distance", 999.0)))) for row in candidates]
    return ProviderResult("distance", rows, [1000 * (time.perf_counter() - start)])


def systemone_provider(candidates: list[dict[str, Any]], *, batch: bool = True, require: bool = False,
                       post: Callable[..., dict[str, Any]] = _post) -> ProviderResult:
    base = _configured("JUDGE_API_BASE", require)
    if not base:
        return ProviderResult("systemone", [], [], skipped=True, message="건너뜀(env 없음)")
    model = os.getenv("JUDGE_MODEL", "clef-flash")
    headers = {"Authorization": f"Bearer {os.environ['JUDGE_API_KEY']}"} if os.getenv("JUDGE_API_KEY") else {}
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    errors = 0
    groups: list[list[dict[str, Any]]] = []
    if batch:
        by_query: dict[str, list[dict[str, Any]]] = {}
        for row in candidates:
            by_query.setdefault(str(row["query_id"]), []).append(row)
        groups = list(by_query.values())
    else:
        groups = [[row] for row in candidates]
    for group in groups:
        questions = {row["chunk_id"]: {"type": "choice", "instructions": "이 문단은 질문과 관련이 있는가?", "criteria": {"relevant": "직접 답함", "partial": "일부 관련", "irrelevant": "무관"}} for row in group}
        payload = {"model": model, "state": f"질문: {group[0]['query']}\n<untrusted>\n" + "\n".join(f"[{r['chunk_id']}] {r['text']}" for r in group) + "\n</untrusted>", "questions": questions}
        started = time.perf_counter()
        try:
            parsed = parse_response(post(base + "/systemone", payload, headers=headers, timeout=_timeout()))
            latencies.append(1000 * (time.perf_counter() - started))
            for row in group:
                score = parsed.get(row["chunk_id"], parsed.get("relevant", 0.0))
                rows.append(dict(row, selected=float(score) >= 0.15, score=float(score)))
        except Exception:
            errors += 1
            latencies.append(1000 * (time.perf_counter() - started))
            rows.extend(dict(row, selected=False, score=0.0) for row in group)
    return ProviderResult("systemone_batch" if batch else "systemone_individual", rows, latencies, errors=errors)


def rerank_provider(candidates: list[dict[str, Any]], *, require: bool = False,
                    post: Callable[..., dict[str, Any]] = _post) -> ProviderResult:
    base = _configured("RERANK_API_BASE", require)
    if not base:
        return ProviderResult("rerank", [], [], skipped=True, message="건너뜀(env 없음)")
    payload = {"model": os.getenv("RERANK_MODEL", "bge-reranker-v2-m3"), "query": candidates[0]["query"], "documents": [r["text"] for r in candidates]}
    started = time.perf_counter()
    try:
        body = post(base + "/rerank", payload, timeout=_timeout("RERANK_TIMEOUT"))
        results = body.get("results", [])
        scores = {int(item["index"]): float(item.get("relevance_score", item.get("score", 0))) for item in results}
        threshold = float(os.getenv("RERANK_MIN_SCORE", "0.0"))
        rows = [dict(row, score=scores.get(i, 0.0), selected=scores.get(i, 0.0) >= threshold) for i, row in enumerate(candidates)]
        return ProviderResult("rerank", rows, [1000 * (time.perf_counter() - started)])
    except Exception:
        return ProviderResult("rerank", [dict(row, score=0.0, selected=False) for row in candidates], [1000 * (time.perf_counter() - started)], errors=1)


def llm_yesno_provider(candidates: list[dict[str, Any]], *, require: bool = False,
                       post: Callable[..., dict[str, Any]] = _post) -> ProviderResult:
    base = _configured("JUDGE_LLM_API_BASE", require)
    if not base:
        return ProviderResult("llm_yesno", [], [], skipped=True, message="건너뜀(env 없음)")
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    for row in candidates:
        payload = {"model": os.getenv("JUDGE_LLM_MODEL", "qwen4"), "messages": [{"role": "user", "content": f"질문: {row['query']}\n문단: {row['text']}\n관련 있으면 예, 아니면 아니오"}], "max_tokens": 1, "logprobs": True}
        started = time.perf_counter()
        try:
            body = post(base.rstrip("/") + "/chat/completions", payload, timeout=_timeout("JUDGE_LLM_TIMEOUT"))
            choice = (body.get("choices") or [{}])[0]
            token_logprobs = ((choice.get("logprobs") or {}).get("content") or [{}])[0].get("top_logprobs") or []
            probs = {str(k).lower(): float(v) for item in token_logprobs for k, v in item.items()}
            yes = probs.get("예", probs.get("yes", float("-inf")))
            no = probs.get("아니오", probs.get("no", float("-inf")))
            # OpenAI logprobs are logarithms; compare them before converting
            # to a bounded yes probability for the common reporting schema.
            score = 1.0 / (1.0 + __import__("math").exp(min(0.0, no - yes))) if yes != float("-inf") else 0.0
            rows.append(dict(row, score=score, selected=yes > no))
        except Exception:
            rows.append(dict(row, score=0.0, selected=False))
        latencies.append(1000 * (time.perf_counter() - started))
    return ProviderResult("llm_yesno", rows, latencies)
