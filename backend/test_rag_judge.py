from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from app import config
from app.routers import system
from app.services import judge_client, rag_judge


@pytest.fixture(autouse=True)
def reset_circuit(monkeypatch):
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())


def _candidates(count: int) -> tuple[dict[str, str], ...]:
    return tuple(
        {"chunk_id": f"chunk-{index}", "text": f"합성 후보 문단 {index}"}
        for index in range(count)
    )


def test_rag_judge_mode_defaults_off_and_enforce_is_downgraded(monkeypatch):
    monkeypatch.delenv("RAG_JUDGE_MODE", raising=False)
    assert config.rag_judge_mode() == "off"

    monkeypatch.setenv("RAG_JUDGE_MODE", "shadow")
    assert config.rag_judge_mode() == "shadow"

    monkeypatch.setenv("RAG_JUDGE_MODE", "enforce")
    assert config.rag_judge_mode() == "shadow"

    monkeypatch.setenv("RAG_JUDGE_MODE", "unknown")
    assert config.rag_judge_mode() == "off"


def test_judge_concurrency_defaults_to_existing_top_k_and_is_bounded(monkeypatch):
    monkeypatch.setenv("RAG_TOP_K", "7")
    monkeypatch.delenv("RAG_JUDGE_CONCURRENCY", raising=False)
    assert config.rag_judge_top_n() == 7
    assert config.rag_judge_concurrency() == 7

    monkeypatch.setenv("RAG_JUDGE_CONCURRENCY", "99")
    assert config.rag_judge_concurrency() == 20
    monkeypatch.setenv("RAG_JUDGE_CONCURRENCY", "invalid")
    assert config.rag_judge_concurrency() == 7


def test_six_candidates_are_judged_once_each_in_parallel(monkeypatch):
    monkeypatch.setattr(config, "rag_judge_timeout", lambda: 1.0)
    monkeypatch.setattr(config, "rag_judge_concurrency", lambda: 6)
    monkeypatch.setattr(config, "rag_judge_model", lambda: "clef-flash")
    barrier = threading.Barrier(6)
    active = 0
    peak_active = 0
    lock = threading.Lock()
    calls: list[str] = []
    audit_capture: dict[str, Any] = {}
    metrics: list[dict[str, Any]] = []

    def fake_judge(query: str, text: str) -> float:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            calls.append(text)
        barrier.wait(timeout=1.0)
        time.sleep(0.01)
        with lock:
            active -= 1
        return 0.9

    monkeypatch.setattr(rag_judge, "judge_chunk", fake_judge)
    monkeypatch.setattr(rag_judge, "record_llm_call", lambda **kwargs: metrics.append(kwargs))
    monkeypatch.setattr(
        rag_judge,
        "_persist_shadow_audit",
        lambda user_id, query, outcomes, total_ms, status: audit_capture.update(
            {"outcomes": outcomes, "total_ms": total_ms, "status": status}
        ),
    )

    rag_judge._process_job(rag_judge._JudgeJob("합성 질의", "user-1", _candidates(6)))

    assert len(calls) == 6
    assert len(set(calls)) == 6
    assert peak_active == 6
    assert audit_capture["status"] == "ok"
    assert len(audit_capture["outcomes"]) == 6
    assert all(item.status == "ok" and item.score == pytest.approx(0.9) for item in audit_capture["outcomes"])
    assert len(metrics) == 6
    assert all(item["purpose"] == "rag_judge" for item in metrics)


def test_one_chunk_timeout_preserves_other_results_and_marks_per_chunk_status(monkeypatch):
    monkeypatch.setattr(config, "rag_judge_timeout", lambda: 0.5)
    monkeypatch.setattr(config, "rag_judge_concurrency", lambda: 6)
    monkeypatch.setattr(config, "rag_judge_model", lambda: "clef-flash")
    captured: dict[str, Any] = {}

    def fake_judge(_query: str, text: str) -> float:
        if text.endswith("0"):
            raise httpx.ReadTimeout("synthetic timeout")
        return 0.4

    monkeypatch.setattr(rag_judge, "judge_chunk", fake_judge)
    monkeypatch.setattr(rag_judge, "record_llm_call", lambda **_kwargs: None)
    monkeypatch.setattr(
        rag_judge,
        "_persist_shadow_audit",
        lambda user_id, query, outcomes, total_ms, status: captured.update(
            {"outcomes": outcomes, "total_ms": total_ms, "status": status}
        ),
    )

    rag_judge._process_job(rag_judge._JudgeJob("합성 질의", "user-1", _candidates(6)))

    assert captured["status"] == "timeout"
    outcomes = captured["outcomes"]
    assert [item.status for item in outcomes] == ["timeout", "ok", "ok", "ok", "ok", "ok"]
    assert outcomes[0].error == "ReadTimeout"
    assert all(item.score == pytest.approx(0.4) for item in outcomes[1:])


def test_overall_deadline_does_not_wait_for_a_slow_worker_thread(monkeypatch):
    monkeypatch.setattr(config, "rag_judge_timeout", lambda: 0.05)
    monkeypatch.setattr(config, "rag_judge_concurrency", lambda: 1)
    entered = threading.Event()
    release = threading.Event()
    captured: dict[str, Any] = {}

    def slow_judge(_query: str, _text: str) -> float:
        entered.set()
        release.wait(timeout=1.0)
        return 0.9

    monkeypatch.setattr(rag_judge, "judge_chunk", slow_judge)
    monkeypatch.setattr(rag_judge, "record_llm_call", lambda **_kwargs: None)
    monkeypatch.setattr(
        rag_judge,
        "_persist_shadow_audit",
        lambda _user, _query, outcomes, total_ms, status: captured.update(
            {"outcomes": outcomes, "total_ms": total_ms, "status": status}
        ),
    )

    started = time.monotonic()
    rag_judge._process_job(rag_judge._JudgeJob("합성 질의", "user-1", _candidates(1)))
    elapsed = time.monotonic() - started
    assert entered.is_set()
    assert elapsed < 0.5
    assert captured["status"] == "timeout"
    assert captured["outcomes"][0].error == "overall_deadline"
    release.set()


def test_shadow_submission_is_nonblocking_caps_candidates_and_does_not_mutate_results(monkeypatch):
    jobs: queue.Queue[rag_judge._JudgeJob] = queue.Queue(maxsize=2)
    monkeypatch.setattr(rag_judge, "_jobs", jobs)
    monkeypatch.setattr(rag_judge, "_worker", None)
    monkeypatch.setenv("RAG_JUDGE_MODE", "shadow")
    monkeypatch.setenv("RAG_JUDGE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("RAG_TOP_K", "2")

    started = threading.Event()
    release = threading.Event()
    captured_jobs: list[rag_judge._JudgeJob] = []

    def hold_job(job: rag_judge._JudgeJob) -> None:
        captured_jobs.append(job)
        started.set()
        release.wait(timeout=1.0)

    monkeypatch.setattr(rag_judge, "_process_job", hold_job)
    results = [
        {"chunk_id": f"chunk-{index}", "text": f"합성 문단 {index}", "score": 0.02}
        for index in range(4)
    ]
    original = [dict(item) for item in results]

    started_at = time.monotonic()
    rag_judge.submit_shadow_judgement("합성 질의", "user-1", results)
    elapsed = time.monotonic() - started_at

    assert elapsed < 0.5
    assert started.wait(timeout=1.0)
    queued = captured_jobs[0]
    assert len(queued.candidates) == 2
    assert results == original
    release.set()
    jobs.join()
    assert results == original


def test_audit_keeps_existing_action_and_fields_without_raw_query(monkeypatch):
    captured: dict[str, Any] = {}

    @contextmanager
    def fake_db():
        yield object()

    def fake_audit(_conn, user_id, action, details):
        captured.update({"user_id": user_id, "action": action, "details": details})

    monkeypatch.setattr(rag_judge, "get_db", fake_db)
    monkeypatch.setattr(rag_judge, "audit", fake_audit)
    query = "synthetic private query text"
    outcomes = [
        rag_judge._ChunkOutcome("chunk-1", "ok", 18, 0.9),
        rag_judge._ChunkOutcome("chunk-2", "timeout", 100, error="ReadTimeout"),
    ]

    rag_judge._persist_shadow_audit("user-1", query, outcomes, 120, "timeout")

    details = captured["details"]
    assert captured["action"] == "rag.judge.shadow"
    assert details["mode"] == "shadow"
    assert details["threshold"] == 0.5
    assert details["candidate_count"] == 2
    assert details["would_keep"] == 1
    assert details["would_filter"] == 0
    assert details["scores"] == [{"chunk_id": "chunk-1", "score": 0.9}]
    assert details["status"] == "timeout"
    assert details["latency_ms"] == 120
    assert details["query_sha256_12"] == hashlib.sha256(query.encode()).hexdigest()[:12]
    assert details["request_shape"] == "per_chunk"
    assert [item["status"] for item in details["chunk_results"]] == ["ok", "timeout"]
    assert query not in json.dumps(details)
    assert "RAG_JUDGE_URL" not in json.dumps(details)


def test_health_exposes_only_safe_judge_circuit_summary(monkeypatch):
    monkeypatch.setattr(system, "model_configured", lambda: False)
    monkeypatch.setattr(system.search_providers, "selected_providers", lambda: [])
    monkeypatch.setattr(system, "circuit_state", lambda: "disabled")
    monkeypatch.setattr(system, "vector_store_available", lambda: False)
    monkeypatch.setattr(system, "rag_judge_circuit_state", lambda: "half_open")
    monkeypatch.setenv("RAG_JUDGE_MODE", "shadow")
    monkeypatch.setenv("RAG_JUDGE_URL", "http://127.0.0.1:9/v1")

    payload = system.health()

    assert payload["rag_judge"] == {
        "mode": "shadow",
        "configured": True,
        "circuit": "half_open",
    }
    assert all(isinstance(value, bool) for key, value in payload.items() if key != "rag_judge")
    assert "RAG_JUDGE_URL" not in json.dumps(payload)
    assert "127.0.0.1" not in json.dumps(payload)
