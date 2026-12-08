from __future__ import annotations

"""Best-effort shadow-only relatedness judgments for retrieved RAG chunks."""

import hashlib
import httpx
import logging
import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

from app import config
from app.database import get_db
from app.services.judge_client import CircuitOpenError, judge_chunk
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


@dataclass(frozen=True)
class _ChunkOutcome:
    chunk_id: str
    status: str
    latency_ms: int
    score: float | None = None
    error: str | None = None


_jobs: queue.Queue[_JudgeJob] = queue.Queue(maxsize=_QUEUE_CAPACITY)
_worker_lock = threading.Lock()
_worker: threading.Thread | None = None


def _classify_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout", type(exc).__name__
    if isinstance(exc, CircuitOpenError):
        return "circuit_open", type(exc).__name__
    return "error", type(exc).__name__


def _judge_one(query: str, candidate: dict[str, str]) -> _ChunkOutcome:
    started = time.perf_counter()
    try:
        score = judge_chunk(query, candidate["text"])
        return _ChunkOutcome(
            chunk_id=candidate["chunk_id"],
            status="ok",
            latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
            score=float(score),
        )
    except Exception as exc:
        status, error = _classify_error(exc)
        return _ChunkOutcome(
            chunk_id=candidate["chunk_id"],
            status=status,
            latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
            error=error,
        )


def _judge_candidates(
    query: str, candidates: tuple[dict[str, str], ...]
) -> list[_ChunkOutcome]:
    if not candidates:
        return []
    timeout_seconds = config.rag_judge_timeout()
    deadline_seconds = timeout_seconds * 2.0
    workers = min(config.rag_judge_concurrency(), len(candidates))
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rag-judge-chunk")
    submitted_at: dict[Future[_ChunkOutcome], float] = {}
    candidate_by_future: dict[Future[_ChunkOutcome], dict[str, str]] = {}
    try:
        for candidate in candidates:
            future = executor.submit(_judge_one, query, candidate)
            submitted_at[future] = time.perf_counter()
            candidate_by_future[future] = candidate
        done, pending = wait(tuple(submitted_at), timeout=deadline_seconds)
        by_chunk: dict[str, _ChunkOutcome] = {}
        for future in done:
            try:
                outcome = future.result()
            except Exception as exc:
                status, error = _classify_error(exc)
                candidate = candidate_by_future[future]
                outcome = _ChunkOutcome(
                    chunk_id=candidate["chunk_id"], status=status,
                    latency_ms=max(0, int((time.perf_counter() - submitted_at[future]) * 1000)),
                    error=error,
                )
            by_chunk[outcome.chunk_id] = outcome
        for future in pending:
            future.cancel()
            candidate = candidate_by_future[future]
            by_chunk[candidate["chunk_id"]] = _ChunkOutcome(
                chunk_id=candidate["chunk_id"],
                status="timeout",
                latency_ms=max(0, int((time.perf_counter() - submitted_at[future]) * 1000)),
                error="overall_deadline",
            )
        return [by_chunk[candidate["chunk_id"]] for candidate in candidates]
    finally:
        # Do not let a misbehaving transport hold the queue worker past its
        # explicit overall deadline; each HTTP request also has its own timeout.
        executor.shutdown(wait=False, cancel_futures=True)


def _status_summary(outcomes: list[_ChunkOutcome]) -> str:
    statuses = {outcome.status for outcome in outcomes}
    for status in ("timeout", "error", "circuit_open"):
        if status in statuses:
            return status
    return "ok"


def _record_chunk_metrics(user_id: str, outcomes: list[_ChunkOutcome]) -> None:
    model = config.rag_judge_model()
    for outcome in outcomes:
        # An open-circuit skip made no provider request and is not an LLM call.
        if outcome.status == "circuit_open":
            continue
        try:
            record_llm_call(
                user_id=user_id,
                model=model,
                purpose="rag_judge",
                total_ms=outcome.latency_ms,
                status=outcome.status,
                error=outcome.error,
            )
        except Exception:
            logger.warning("RAG judge call metrics could not be recorded")


def _persist_shadow_audit(
    user_id: str,
    query: str,
    outcomes: list[_ChunkOutcome],
    total_latency_ms: int,
    status: str,
) -> None:
    successful = [outcome for outcome in outcomes if outcome.status == "ok" and outcome.score is not None]
    kept = sum(float(outcome.score) >= _JUDGE_THRESHOLD for outcome in successful)
    details = {
        "mode": "shadow",
        "threshold": _JUDGE_THRESHOLD,
        "candidate_count": len(outcomes),
        "would_keep": kept,
        "would_filter": len(successful) - kept,
        "scores": [
            {"chunk_id": outcome.chunk_id, "score": round(float(outcome.score), 6)}
            for outcome in successful
        ],
        "status": status,
        "latency_ms": total_latency_ms,
        "query_sha256_12": hashlib.sha256(query.encode("utf-8", "replace")).hexdigest()[:12],
        "request_shape": "per_chunk",
        "chunk_results": [
            {
                "chunk_id": outcome.chunk_id,
                "status": outcome.status,
                "latency_ms": outcome.latency_ms,
                **({"score": round(float(outcome.score), 6)} if outcome.score is not None else {}),
            }
            for outcome in outcomes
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
    try:
        outcomes = _judge_candidates(job.query, job.candidates)
    except Exception as exc:
        logger.warning("RAG judge shadow job failed (%s)", type(exc).__name__)
        outcomes = [
            _ChunkOutcome(
                chunk_id=candidate["chunk_id"], status="error", latency_ms=0,
                error=type(exc).__name__,
            )
            for candidate in job.candidates
        ]
    total_latency_ms = max(0, int((time.perf_counter() - started) * 1000))
    status = _status_summary(outcomes)
    _record_chunk_metrics(job.user_id, outcomes)
    _persist_shadow_audit(job.user_id, job.query, outcomes, total_latency_ms, status)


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
        top_n = config.rag_judge_top_n()
        job_candidates = tuple(
            {"chunk_id": str(item["chunk_id"]), "text": str(item.get("text", ""))}
            for item in candidates[:top_n]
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
