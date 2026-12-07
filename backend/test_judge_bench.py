from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from evals.judge_bench.data import read_jsonl, synthetic_candidates
from evals.judge_bench.metrics import decision_table, summarize
from evals.judge_bench.providers import llm_yesno_provider, parse_response, rerank_provider, systemone_provider


def test_synthetic_candidate_contract_and_metrics():
    rows = synthetic_candidates()
    assert len(rows) >= 30
    assert {row["relevance_label"] for row in rows} == {"relevant", "partial", "irrelevant"}
    selected = [dict(row, selected=row["relevance_label"] == "relevant", score=1.0 if row["relevance_label"] == "relevant" else 0.0) for row in rows]
    summary = summarize(selected, [10.0, 20.0, 30.0])
    assert summary["relevant_retained"] == summary["answer_queries"]
    assert summary["irrelevant_query_leakage"] == 0
    assert summary["paraphrase_top1"] == 1.0


def test_systemone_batch_request_shape_and_parse(monkeypatch):
    rows = synthetic_candidates()[:2]
    calls = []

    def fake_post(url, payload, headers=None, timeout=None):
        calls.append((url, payload, headers, timeout))
        return {"decisions": {"c01": {"probability": 0.8}, "c02": {"probability": 0.1}}}

    monkeypatch.setenv("JUDGE_API_BASE", "http://judge.test/v1")
    result = systemone_provider(rows, batch=True, post=fake_post)
    assert result.errors == 0
    assert len(calls) == 1
    assert calls[0][0].endswith("/systemone")
    assert "<untrusted>" in calls[0][1]["state"]
    assert calls[0][1]["questions"]
    assert result.rows[0]["selected"] is True
    assert parse_response({"choices": [{"probabilities": {"relevant": 0.7}}]}) == {"relevant": 0.7}


def test_rerank_request_shape_and_error_is_fail_open(monkeypatch):
    rows = synthetic_candidates()[:2]
    calls = []

    def fake_post(url, payload, headers=None, timeout=None):
        calls.append((url, payload, timeout))
        return {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.1}]}

    monkeypatch.setenv("RERANK_API_BASE", "http://rerank.test/v1")
    result = rerank_provider(rows, post=fake_post)
    assert calls[0][0].endswith("/rerank")
    assert calls[0][1]["documents"] == [row["text"] for row in rows]
    assert result.rows[0]["selected"] is True

    def broken(*args, **kwargs):
        raise httpx.ReadTimeout("offline")

    failed = rerank_provider(rows, post=broken)
    assert failed.errors == 1
    assert all(row["selected"] is False for row in failed.rows)


def test_llm_yesno_uses_one_token_and_logprobs(monkeypatch):
    calls = []

    def fake_post(url, payload, headers=None, timeout=None):
        calls.append((url, payload))
        return {"choices": [{"logprobs": {"content": [{"top_logprobs": [{"예": -0.1, "아니오": -2.0}]}]}}]}

    monkeypatch.setenv("JUDGE_LLM_API_BASE", "http://llm.test/v1")
    result = llm_yesno_provider(synthetic_candidates()[:1], post=fake_post)
    assert calls[0][1]["max_tokens"] == 1
    assert calls[0][1]["logprobs"] is True
    assert result.rows[0]["selected"] is True


def test_missing_env_skips_and_require_fails(monkeypatch):
    for key in ("JUDGE_API_BASE", "RERANK_API_BASE", "JUDGE_LLM_API_BASE"):
        monkeypatch.delenv(key, raising=False)
    assert systemone_provider([], require=False).skipped
    assert rerank_provider([], require=False).skipped
    assert llm_yesno_provider([], require=False).skipped
    with pytest.raises(RuntimeError, match="env 없음"):
        systemone_provider([], require=True)


def test_decision_rule_prioritizes_recall_then_leakage_then_latency():
    table = decision_table({"slow_clean": {"relevant_retained": 13, "answer_queries": 13, "irrelevant_query_leakage": 0, "latency_p95_ms": 99},
                            "fast_leaky": {"relevant_retained": 13, "answer_queries": 13, "irrelevant_query_leakage": 2, "latency_p95_ms": 1},
                            "ineligible": {"relevant_retained": 12, "answer_queries": 13, "irrelevant_query_leakage": 0, "latency_p95_ms": 0}})
    assert next(row for row in table if row["provider"] == "slow_clean")["recommended"] is True
    assert next(row for row in table if row["provider"] == "ineligible")["eligible_13_of_13"] is False


def test_no_network_in_default_cli_data(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(httpx, "post", forbidden)
    assert len(synthetic_candidates()) >= 30
