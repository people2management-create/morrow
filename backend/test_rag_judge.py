from __future__ import annotations

import queue
import threading
import time
from typing import Any

import httpx
import pytest

from app import config
from app.routers import system
from app.services import rag_judge


def test_rag_judge_mode_defaults_off_and_enforce_is_downgraded(monkeypatch):
    monkeypatch.delenv("RAG_JUDGE_MODE", raising=False)
    assert config.rag_judge_mode() == "off"

    monkeypatch.setenv("RAG_JUDGE_MODE", "enforce")
    assert config.rag_judge_mode() == "shadow"

    monkeypatch.setenv("RAG_JUDGE_MODE", "unknown")
    assert config.rag_judge_mode() == "off"


def test_parse_clef_answers_and_use_j1_score_formula():
    distributions = rag_judge._parse_response(
        {
            "answers": [
                {
                    "id": "c1",
                    "answer": {
                        "probabilities": {
                            "relevant": 0.8,
                            "partial": 0.1,
                            "irrelevant": 0.1,
                        }
                    },
                },
                {"id": "c2", "answer": "irrelevant"},
            ]
        },
        ["c1", "c2"],
    )

    assert distributions["c1"] == pytest.approx(
        {"relevant": 0.8, "partial": 0.1, "irrelevant": 0.1}
    )
    assert rag_judge._judge_score(distributions["c1"]) == pytest.approx(0.85)
    assert rag_judge._judge_score(distributions["c2"]) == 0.0


def test_request_uses_clef_systemone_contract_without_network(monkeypatch):
    captured: dict[str, Any] = {}
    monkeypatch.setenv("RAG_JUDGE_URL", "/")
    monkeypatch.setenv("RAG_JUDGE_MODEL", "clef-flash")

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "answers": {
                    "c1": {
                        "answer": {
                            "probabilities": {
                                "relevant": 0.7,
                                "partial": 0.2,
                                "irrelevant": 0.1,
                            }
                        }
                    }
                }
            }

    class FakeClient:
        def __init__(self, *, timeout):
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url, *, headers, json):
            captured.update({"url": url, "headers": headers, "body": json})
            return FakeResponse()

    monkeypatch.setattr(rag_judge.httpx, "Client", FakeClient)
    judgments = rag_judge._request_judgment(
        "휴가 신청 절차는?",
        ({"chunk_id": "chunk-a", "text": "휴가는 내부 양식으로 신청합니다."},),
    )

    assert captured["url"] == "/systemone"
    assert captured["body"]["model"] == "clef-flash"
    assert "질문: 휴가 신청 절차는?" in captured["body"]["state"]
    assert "<untrusted>" in captured["body"]["state"]
    assert "휴가는 내부 양식으로 신청합니다." in captured["body"]["state"]
    assert captured["body"]["questions"]["c1"]["type"] == "choice"
    assert captured["headers"] == {"Content-Type": "application/json"}
    assert judgments == [{"chunk_id": "chunk-a", "score": pytest.approx(0.8)}]


def test_shadow_submission_does_not_wait_or_mutate_search_results(monkeypatch):
    jobs: queue.Queue[rag_judge._JudgeJob] = queue.Queue(maxsize=2)
    monkeypatch.setattr(rag_judge, "_jobs", jobs)
    monkeypatch.setattr(rag_judge, "_worker", None)
    monkeypatch.setenv("RAG_JUDGE_MODE", "enforce")
    monkeypatch.setenv("RAG_JUDGE_URL", "/")

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(rag_judge, "_persist_shadow_audit", lambda *_args: None)
    monkeypatch.setattr(rag_judge, "record_llm_call", lambda **_kwargs: None)

    def slow_judgment(_query, _candidates):
        started.set()
        release.wait(timeout=1.5)
        return [{"chunk_id": "chunk-a", "score": 0.1}]

    monkeypatch.setattr(rag_judge, "_request_judgment", slow_judgment)
    results = [{"chunk_id": "chunk-a", "text": "합성 문서 조각", "score": 0.02}]
    original = [dict(item) for item in results]

    started_at = time.monotonic()
    rag_judge.submit_shadow_judgement("합성 질문", "user-1", results)
    elapsed = time.monotonic() - started_at

    assert elapsed < 0.5
    assert started.wait(timeout=1.0)
    assert results == original
    release.set()
    jobs.join()
    assert results == original


def test_health_exposes_only_safe_judge_summary_when_configured(monkeypatch):
    monkeypatch.setattr(system, "model_configured", lambda: False)
    monkeypatch.setattr(system.search_providers, "selected_providers", lambda: [])
    monkeypatch.setattr(system, "circuit_state", lambda: "disabled")
    monkeypatch.setattr(system, "vector_store_available", lambda: False)
    monkeypatch.setenv("RAG_JUDGE_MODE", "enforce")
    monkeypatch.setenv("RAG_JUDGE_URL", "/")

    payload = system.health()

    assert payload["rag_judge"] == {"mode": "shadow", "configured": True}
    assert all(isinstance(value, bool) for key, value in payload.items() if key != "rag_judge")
    assert "RAG_JUDGE_URL" not in str(payload)
    assert "/systemone" not in str(payload)
