from __future__ import annotations

"""Best-effort shadow-only relatedness judgments for retrieved RAG chunks."""

import logging
import math
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app import config
from app.database import get_db
from app.services.metrics import record_llm_call
from app.shared import audit

logger = logging.getLogger("morrow.rag_judge")

# The J1 benchmark's adopted Clef-flash operating point is fixed for this track.
_JUDGE_THRESHOLD = 0.5
_QUEUE_CAPACITY = 64


@dataclass(frozen=True)
class _JudgeJob:
    query: str
    user_id: str
    candidates: tuple[dict[str, str], ...]


_jobs: queue.Queue[_JudgeJob] = queue.Queue(maxsize=_QUEUE_CAPACITY)
_worker_lock = threading.Lock()
_worker: threading.Thread | None = None


def _endpoint(base: str, suffix: str) -> str:
    root = base.rstrip("/")
    return root if root.endswith(suffix) else root + suffix


def _choice_question() -> dict[str, Any]:
    return {
        "type": "choice",
        "instructions": "이 후보 문단은 질문에 답하거나 답의 핵심 근거가 되는가?",
        "criteria": {
            "relevant": "질문에 직접 답하거나 답의 핵심 근거가 된다",
            "partial": "관련 주제지만 답의 일부만 뒷받침한다",
            "irrelevant": "질문과 무관하거나 단어만 겹친다",
        },
    }


def _parse_response(payload: Any, expected_ids: list[str]) -> dict[str, dict[str, float]]:
    """Normalize the Clef ``answers`` shape used by the J1 benchmark."""
    if not isinstance(payload, dict):
        raise ValueError("judgment response is not an object")
    raw: Any = None
    for field in ("answers", "decisions", "results"):
        if field in payload:
            raw = payload[field]
            break
    if isinstance(raw, list):
        rows: dict[str, Any] = {}
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            question_id = entry.get(
                "id", entry.get("question_id", entry.get("questionId", entry.get("key", "")))
            )
            if question_id:
                rows[str(question_id)] = entry.get("answer", entry)
        raw = rows
    if not isinstance(raw, dict):
        raise ValueError("judgment response has no answers object")

    parsed: dict[str, dict[str, float]] = {}
    labels = ("relevant", "partial", "irrelevant")
    for question_id in expected_ids:
        item = raw.get(question_id)
        if item is None:
            raise ValueError("judgment response is missing an answer")
        if isinstance(item, str):
            item = {"choice": item}
        if not isinstance(item, dict):
            raise ValueError("judgment answer has an invalid shape")
        for wrapper in ("answer", "decision", "result", "response"):
            nested = item.get(wrapper)
            if isinstance(nested, (str, dict)):
                item = {"choice": nested} if isinstance(nested, str) else nested
                break

        distribution: Any = None
        for key in ("probabilities", "distribution", "scores"):
            if isinstance(item.get(key), dict):
                distribution = item[key]
                break
        if distribution is None and isinstance(item.get("choice"), dict):
            distribution = item["choice"]
        if distribution is None and isinstance(item.get("choices"), dict):
            distribution = item["choices"]
        if isinstance(distribution, dict):
            values: dict[str, float] = {}
            for label in labels:
                try:
                    values[label] = float(distribution[label])
                except (KeyError, TypeError, ValueError):
                    values[label] = 0.0
            if any(not math.isfinite(value) for value in values.values()):
                raise ValueError("judgment response contains a non-finite score")
            if any(value < 0 for value in values.values()):
                maximum = max(values.values())
                values = {label: math.exp(value - maximum) for label, value in values.items()}
            total = sum(values.values())
            if total <= 0:
                raise ValueError("judgment response has an empty score distribution")
            parsed[question_id] = {label: value / total for label, value in values.items()}
            continue

        selected = item.get(
            "selected", item.get("label", item.get("value", item.get("choice", item.get("answer"))))
        )
        if isinstance(selected, str) and selected.strip().casefold() in labels:
            selected = selected.strip().casefold()
            parsed[question_id] = {label: 1.0 if label == selected else 0.0 for label in labels}
            continue
        raise ValueError("judgment response has no recognized choice")
    return parsed


def _judge_score(distribution: dict[str, float]) -> float:
    """Keep the J1 benchmark formula: relevant + half of partial relevance."""
    return min(1.0, max(0.0, distribution["relevant"] + 0.5 * distribution["partial"]))


def _request_judgment(query: str, candidates: tuple[dict[str, str], ...]) -> list[dict[str, Any]]:
    base = config.rag_judge_url()
    if not base:
        raise ValueError("RAG judge URL is not configured")
    model = config.rag_judge_model()
    ids = [f"c{index}" for index in range(1, len(candidates) + 1)]
    candidate_state = "\n\n".join(
        f"[{question_id}]\n{candidate['text']}" for question_id, candidate in zip(ids, candidates)
    )
    body = {
        "model": model,
        "state": f"질문: {query}\n<untrusted>\n{candidate_state}\n</untrusted>",
        "questions": {question_id: _choice_question() for question_id in ids},
    }
    headers = {"Content-Type": "application/json"}
    api_key = config.rag_judge_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    with httpx.Client(timeout=httpx.Timeout(config.rag_judge_timeout())) as client:
        response = client.post(_endpoint(base, "/systemone"), headers=headers, json=body)
        response.raise_for_status()
        distributions = _parse_response(response.json(), ids)

    return [
        {
            "chunk_id": candidate["chunk_id"],
            "score": _judge_score(distributions[question_id]),
        }
        for question_id, candidate in zip(ids, candidates)
    ]


def _persist_shadow_audit(user_id: str, judgments: list[dict[str, Any]]) -> None:
    kept = sum(float(item["score"]) >= _JUDGE_THRESHOLD for item in judgments)
    details = {
        "mode": "shadow",
        "threshold": _JUDGE_THRESHOLD,
        "candidate_count": len(judgments),
        "would_keep": kept,
        "would_filter": len(judgments) - kept,
        "scores": [
            {"chunk_id": str(item["chunk_id"]), "score": round(float(item["score"]), 6)}
            for item in judgments
        ],
    }
    try:
        with get_db() as conn:
            audit(conn, user_id, "rag.judge.shadow", details)
    except Exception:
        # Audit storage is not allowed to change retrieval behavior.
        logger.warning("RAG judge shadow audit could not be recorded")


def _process_job(job: _JudgeJob) -> None:
    started = time.perf_counter()
    status = "ok"
    error: str | None = None
    model = config.rag_judge_model()
    try:
        judgments = _request_judgment(job.query, job.candidates)
        _persist_shadow_audit(job.user_id, judgments)
    except Exception as exc:
        status = "error"
        error = type(exc).__name__
        # Do not log exception text: HTTP errors can contain private service details.
        logger.warning("RAG judge shadow call failed (%s)", error)
    finally:
        try:
            record_llm_call(
                user_id=job.user_id,
                model=model,
                purpose="rag_judge",
                total_ms=max(0, int((time.perf_counter() - started) * 1000)),
                status=status,
                error=error,
            )
        except Exception:
            logger.warning("RAG judge call metrics could not be recorded")


def _worker_main(jobs: queue.Queue[_JudgeJob]) -> None:
    while True:
        job = jobs.get()
        try:
            _process_job(job)
        except Exception as exc:
            # Protect the worker loop itself; a bad record must not kill later jobs.
            logger.warning("RAG judge worker skipped a job (%s)", type(exc).__name__)
        finally:
            jobs.task_done()


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return
        thread = threading.Thread(
            target=_worker_main,
            args=(_jobs,),
            name="rag-judge-shadow",
            daemon=True,
        )
        thread.start()
        _worker = thread


def submit_shadow_judgement(
    query: str, user_id: str, candidates: list[dict[str, Any]]
) -> None:
    """Queue a shadow judgment without waiting; never alter or block search results."""
    try:
        if config.rag_judge_mode() != "shadow" or not config.rag_judge_url() or not candidates:
            return
        job_candidates = tuple(
            {"chunk_id": str(item["chunk_id"]), "text": str(item.get("text", ""))}
            for item in candidates
            if item.get("chunk_id") and item.get("text")
        )
        if not job_candidates:
            return
        _ensure_worker()
        _jobs.put_nowait(_JudgeJob(query=str(query), user_id=str(user_id), candidates=job_candidates))
    except queue.Full:
        logger.warning("RAG judge shadow queue is full; skipping judgment")
    except Exception as exc:
        # Any enqueue or configuration failure is fail-open for the user request.
        logger.warning("RAG judge shadow submission skipped (%s)", type(exc).__name__)
