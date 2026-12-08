from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx

from evals.judge_bench.cli import main
from evals.judge_bench.providers import run_rerank, run_rerank_preflight
from evals.judge_bench.rerank_eval import evaluate_ranker, render_report, run_reranker_eval


def _candidates() -> list[dict[str, Any]]:
    return [
        {
            "query_id": "q1", "query": "합성 질의", "query_type": "exact",
            "chunk_id": "c1", "text": "정답 문서", "distance": 0.1, "bm25_hit": True,
            "candidate_order": 1, "relevance_label": "relevant",
            "gold_relevant_chunk_ids": ["c1"], "gold_partial_chunk_ids": ["c2"],
        },
        {
            "query_id": "q1", "query": "합성 질의", "query_type": "exact",
            "chunk_id": "c2", "text": "부분 근거 문서", "distance": 0.2, "bm25_hit": True,
            "candidate_order": 2, "relevance_label": "partial",
            "gold_relevant_chunk_ids": ["c1"], "gold_partial_chunk_ids": ["c2"],
        },
        {
            "query_id": "q1", "query": "합성 질의", "query_type": "exact",
            "chunk_id": "c3", "text": "무관 문서", "distance": 0.3, "bm25_hit": False,
            "candidate_order": 3, "relevance_label": "irrelevant",
            "gold_relevant_chunk_ids": ["c1"], "gold_partial_chunk_ids": ["c2"],
        },
    ]


def test_rerank_sorts_scores_by_returned_index_and_accepts_full_endpoint() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/v1/rerank"
        body = json.loads(request.content)
        assert body["documents"] == ["정답 문서", "부분 근거 문서", "무관 문서"]
        return httpx.Response(200, json={"results": [
            {"index": 2, "relevance_score": 0.9},
            {"index": 0, "relevance_score": 0.1},
            {"index": 1, "relevance_score": 0.8},
        ]})

    run = run_rerank(
        _candidates(), {"RERANK_API_BASE": "https://rerank.invalid/v1/rerank"},
        transport=httpx.MockTransport(handler),
    )
    scores = {row["chunk_id"]: row["score"] for row in run["scores"]}
    assert len(seen) == 1
    assert run["errors"] == 0
    assert scores == {"c1": 0.1, "c2": 0.8, "c3": 0.9}


def test_rerank_accepts_host_only_base_for_llama_server_v1_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/rerank"
        return httpx.Response(200, json={"results": [
            {"index": index, "relevance_score": 0.5} for index in range(3)
        ]})

    run = run_rerank(
        _candidates(), {"RERANK_API_BASE": "https://rerank.invalid"},
        transport=httpx.MockTransport(handler),
    )
    assert run["errors"] == 0
    assert len(run["scores"]) == 3


def test_rerank_rejects_missing_duplicate_and_empty_results() -> None:
    invalid_results = [
        [{"index": 0, "relevance_score": 0.7}],
        [
            {"index": 0, "relevance_score": 0.7},
            {"index": 0, "relevance_score": 0.8},
            {"index": 2, "relevance_score": 0.2},
        ],
        [],
    ]
    for results in invalid_results:
        run = run_rerank(
            _candidates(), {"RERANK_API_BASE": "https://rerank.invalid/v1"},
            transport=httpx.MockTransport(lambda request, results=results: httpx.Response(
                200, json={"results": results},
            )),
        )
        assert run["errors"] == 1
        assert run["scores"] == []


def test_rerank_timeout_is_counted_without_response_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    run = run_rerank(
        _candidates(), {"RERANK_API_BASE": "https://rerank.invalid/v1"},
        transport=httpx.MockTransport(handler),
    )
    assert run["timeouts"] == 1
    assert run["errors"] == 0
    assert run["scores"] == []


def test_preflight_without_endpoint_skips_successfully_without_http_client(monkeypatch: Any) -> None:
    monkeypatch.delenv("RERANK_API_BASE", raising=False)

    def forbidden_client(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("missing endpoint must not create an HTTP client")

    monkeypatch.setattr(httpx, "Client", forbidden_client)
    result = run_rerank_preflight({})
    assert result["status"] == "skipped"
    assert "GGUF 대기" in result["message"]
    assert result["latency_ms"] is None


def test_preflight_makes_exactly_one_read_only_synthetic_call() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1/rerank"
        body = json.loads(request.content)
        assert body["model"] == "bge-reranker-v2-m3"
        assert len(body["documents"]) == 1
        assert "합성" in body["query"]
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.42}]})

    result = run_rerank_preflight(
        {"RERANK_API_BASE": "https://rerank.invalid"},
        transport=httpx.MockTransport(handler),
    )
    assert len(seen) == 1
    assert result["status"] == "ok"
    assert "읽기 전용" in result["message"]
    assert result["latency_ms"] >= 0


def test_preflight_classifies_bad_status_and_does_not_print_response_content() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="private host and credential must not be echoed")

    result = run_rerank_preflight(
        {"RERANK_API_BASE": "https://rerank.invalid/v1"},
        transport=httpx.MockTransport(handler),
    )
    assert result["status"] == "error"
    assert "404" in result["message"]
    assert "private host" not in result["message"]
    assert "credential" not in result["message"]


def test_rerank_metrics_match_hand_calculation_for_ndcg_and_mrr() -> None:
    candidates = _candidates()
    run = {
        "name": "rerank", "direction": "higher", "status": "ok",
        "latencies_ms": [10.0, 20.0, 30.0], "errors": 0, "timeouts": 0,
        "scores": [
            {"query_id": "q1", "chunk_id": "c1", "score": 0.1},
            {"query_id": "q1", "chunk_id": "c2", "score": 0.8},
            {"query_id": "q1", "chunk_id": "c3", "score": 0.9},
        ],
    }
    result = evaluate_ranker(candidates, run, k=2, include_thresholds=True)
    assert result["top_k_retention"] == {"retained": 1, "retrieval_top_k_count": 2, "rate": 0.5}
    assert result["relevant_chunks"]["gold_in_top_k"] == 0
    assert result["relevant_chunks"]["lost_after_ranking"] == 1
    assert result["relevant_chunks"]["recall_at_k"] == 0
    assert result["irrelevant_leakage"]["irrelevant_chunks_in_top_k"] == 1
    assert result["ndcg_at_k"]["query_count"] == 1
    expected_ndcg = (1 / math.log2(3)) / (3 + 1 / math.log2(3))
    assert math.isclose(result["ndcg_at_k"]["value"], expected_ndcg, rel_tol=1e-12)
    assert result["mrr"] == {"value": 1 / 3, "query_count": 1}
    assert result["latency_p50_ms"] == 20.0
    assert result["coverage"]["complete"] is True
    assert result["score_threshold_candidates"]


def test_compare_uses_same_candidate_file_and_report_omits_original_text() -> None:
    candidates = _candidates()
    runs = [
        {"name": "distance", "direction": "lower", "scores": [
            {"query_id": "q1", "chunk_id": row["chunk_id"], "score": row["distance"]}
            for row in candidates
        ]},
        {"name": "systemone_individual", "direction": "higher", "status": "skipped", "scores": []},
        {"name": "rerank", "direction": "higher", "status": "skipped", "scores": []},
    ]
    report = {
        "k": 2, "candidate_count": len(candidates), "query_count": 1,
        "rankers": [evaluate_ranker(candidates, run, k=2, include_thresholds=run["name"] == "rerank") for run in runs],
    }
    markdown = render_report(report)
    assert "nDCG@k" in markdown
    assert "리랭커 점수 임계 후보" in markdown
    assert all(row["candidate_count"] == len(candidates) for row in report["rankers"])
    assert "합성 질의" not in markdown
    assert "정답 문서" not in markdown


def test_preflight_cli_returns_zero_and_clear_message_when_gguf_is_pending(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.delenv("RERANK_API_BASE", raising=False)
    code = main(["preflight"])
    assert code == 0
    assert "GGUF 대기" in capsys.readouterr().out


def test_rerank_eval_cli_skips_unconfigured_models_without_network(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.delenv("RERANK_API_BASE", raising=False)
    monkeypatch.delenv("JUDGE_API_BASE", raising=False)
    candidate_path = tmp_path / "synthetic-candidates.jsonl"
    candidate_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in _candidates()) + "\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "out" / "report.md"
    result_path = tmp_path / "out" / "results.json"
    code = main([
        "rerank-eval", "--candidates", str(candidate_path), "--k", "2",
        "--output", str(report_path), "--results", str(result_path),
    ])
    output = capsys.readouterr().out
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert code == 0
    assert report_path.exists()
    assert "rerank" in output
    assert "정답 문서" not in output
    assert "합성 질의" not in json.dumps(payload, ensure_ascii=False)
    assert [row["name"] for row in payload["report"]["rankers"]] == [
        "distance", "systemone_individual", "rerank",
    ]
    assert payload["report"]["rankers"][1]["status"] == "skipped"
    assert payload["report"]["rankers"][2]["status"] == "skipped"
    assert payload["report"]["rankers"][1]["top_k_retention"]["rate"] is None
    assert "| rerank | skipped | — | — |" in output


def test_full_reranker_evaluation_calls_only_mock_transport() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/v1/rerank"
        body = json.loads(request.content)
        return httpx.Response(200, json={"results": [
            {"index": index, "relevance_score": 1.0 - index / len(body["documents"])}
            for index in range(len(body["documents"]))
        ]})

    report = run_reranker_eval(
        _candidates(), {"RERANK_API_BASE": "https://rerank.invalid"}, k=2,
        transport=httpx.MockTransport(handler),
    )
    assert len(seen) == 1
    assert [row["name"] for row in report["rankers"]] == [
        "distance", "systemone_individual", "rerank",
    ]
    assert report["rankers"][0]["coverage"]["complete"] is True
    assert report["rankers"][1]["status"] == "skipped"
    assert report["rankers"][2]["coverage"]["complete"] is True
