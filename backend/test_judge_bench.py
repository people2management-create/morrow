from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from evals.judge_bench.cli import main
from evals.judge_bench.datasets import (
    DEFAULT_CORPUS_DIR,
    DEFAULT_QUERIES,
    DEFAULT_SAMPLE_CANDIDATES,
    build_candidates,
    load_candidates,
)
from evals.judge_bench.metrics import evaluate_run, score_coverage
from evals.judge_bench.providers import (
    parse_response,
    run_llm_yesno,
    run_rerank,
    run_systemone,
)


def _small_candidates() -> list[dict[str, Any]]:
    return [
        {
            "query_id": "q1", "query": "휴가 신청", "query_type": "exact",
            "chunk_id": "c1", "text": "휴가는 3일 전에 신청합니다.", "distance": 0.4,
            "bm25_hit": True, "relevance_label": "relevant", "candidate_order": 1,
        },
        {
            "query_id": "q1", "query": "휴가 신청", "query_type": "exact",
            "chunk_id": "c2", "text": "복지 포인트 안내입니다.", "distance": 0.9,
            "bm25_hit": False, "relevance_label": "irrelevant", "candidate_order": 2,
        },
        {
            "query_id": "q2", "query": "휴가를 언제 올려요", "query_type": "paraphrase",
            "chunk_id": "c3", "text": "휴가는 3일 전에 신청합니다.", "distance": 0.8,
            "bm25_hit": True, "relevance_label": "relevant", "candidate_order": 1,
        },
        {
            "query_id": "q3", "query": "김치찌개 조리법", "query_type": "irrelevant",
            "chunk_id": "c4", "text": "휴가는 3일 전에 신청합니다.", "distance": 0.7,
            "bm25_hit": False, "relevance_label": "irrelevant", "candidate_order": 1,
        },
    ]


def _clear_provider_env(monkeypatch: Any) -> None:
    for name in (
        "EMBEDDINGS_API_BASE", "EMBEDDINGS_API_KEY", "EMBEDDINGS_MODEL",
        "JUDGE_API_BASE", "JUDGE_MODEL", "JUDGE_API_KEY", "JUDGE_TIMEOUT",
        "RERANK_API_BASE", "RERANK_MODEL", "RERANK_TIMEOUT",
        "JUDGE_LLM_API_BASE", "JUDGE_LLM_MODEL", "JUDGE_LLM_API_KEY", "JUDGE_LLM_TIMEOUT",
        "JUDGE_LLM_REASONING_EFFORT", "JUDGE_LLM_ENABLE_THINKING",
    ):
        monkeypatch.delenv(name, raising=False)


def test_sample_candidate_file_has_synthetic_21_query_shape() -> None:
    rows = load_candidates(DEFAULT_SAMPLE_CANDIDATES)
    query_types: dict[str, str] = {}
    by_query: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        query_types[row["query_id"]] = row["query_type"]
        by_query.setdefault(row["query_id"], []).append(row)
        assert row["distance_kind"] == "synthetic"
        assert row["source"] in {"policy_synthetic.txt", "benefits_synthetic.txt"}
        assert "gold_relevant_chunk_ids" in row
        assert "gold_partial_chunk_ids" in row
        assert len(row["text"]) > 0
    assert len(query_types) == 21
    assert sum(value == "exact" for value in query_types.values()) == 5
    assert sum(value == "paraphrase" for value in query_types.values()) == 8
    assert sum(value == "irrelevant" for value in query_types.values()) == 8
    assert len(rows) == 21 * 6
    assert all(len(items) == 6 for items in by_query.values())
    relevant_queries = {
        query_id for query_id, items in by_query.items()
        if any(item["relevance_label"] == "relevant" for item in items)
    }
    assert len(relevant_queries) == 13


def test_build_uses_temporary_fts_database_and_fake_embeddings(tmp_path: Path, monkeypatch: Any) -> None:
    _clear_provider_env(monkeypatch)
    output = tmp_path / "candidates.jsonl"
    summary = build_candidates(
        corpus_dir=DEFAULT_CORPUS_DIR,
        queries_path=DEFAULT_QUERIES,
        output_path=output,
        top_k=6,
    )
    rows = load_candidates(output)
    assert summary["temporary_database"] is True
    assert summary["distance_kind"] == "synthetic"
    assert summary["chunk_count"] == 30
    assert summary["query_count"] == 21
    assert len(rows) == 126
    assert not (tmp_path / "candidates.sqlite").exists()


def test_build_rejects_gold_ids_missing_from_corpus(tmp_path: Path, monkeypatch: Any) -> None:
    _clear_provider_env(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "policy.txt").write_text("휴가는 사전에 신청합니다.", encoding="utf-8")
    queries = tmp_path / "queries.jsonl"
    queries.write_text(json.dumps({
        "id": "q1", "query": "휴가 신청", "query_type": "exact",
        "relevant_chunk_ids": ["policy.txt#chunk-9999"],
    }) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="없는 chunk ID"):
        build_candidates(corpus_dir=corpus, queries_path=queries, output_path=tmp_path / "out.jsonl")


def test_remote_embedding_request_is_openai_compatible_and_mocked(monkeypatch: Any) -> None:
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBEDDINGS_MODEL", "test-embed")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1/embeddings"
        body = json.loads(request.content)
        assert body["model"] == "test-embed"
        assert body["input"]
        return httpx.Response(200, json={
            "data": [{"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(body["input"])],
        })

    # The builder's only remote operation is sent through this MockTransport.
    rows = build_candidates(
        corpus_dir=DEFAULT_CORPUS_DIR,
        queries_path=DEFAULT_QUERIES,
        output_path=Path("/tmp/judge-bench-remote-test.jsonl"),
        top_k=1,
        transport=httpx.MockTransport(handler),
    )
    assert rows["distance_kind"] == "embedding_server"
    assert seen


def test_systemone_individual_and_batched_contract_uses_mock_transport() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/systemone"
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "clef-flash"
        assert "<untrusted>" in body["state"]
        return httpx.Response(200, json={
            "decisions": {
                question_id: {
                    "probabilities": {"relevant": 0.8, "partial": 0.1, "irrelevant": 0.1}
                }
                for question_id in body["questions"]
            }
        })

    results = run_systemone(
        _small_candidates()[:2],
        {"JUDGE_API_BASE": "https://judge.invalid/v1", "JUDGE_MODEL": "clef-flash"},
        transport=httpx.MockTransport(handler),
    )
    assert [row["name"] for row in results] == ["systemone_individual", "systemone_batch"]
    assert len(requests) == 3  # two individual calls plus one query-batched call
    assert len(results[0]["scores"]) == 2
    assert len(results[1]["scores"]) == 2
    assert all(math.isclose(row["score"], 0.85) for result in results for row in result["scores"])
    assert results[0]["depends_on_evo"] is True
    assert requests[-1]["questions"].keys() == {"c1", "c2", "enough"}


def test_systemone_parser_accepts_only_expected_ids_and_discrete_decision() -> None:
    parsed = parse_response({"decisions": {"x": {"choice": "relevant"}}}, ["x"])
    assert parsed["x"] == {"relevant": 1.0, "partial": 0.0, "irrelevant": 0.0}


def test_systemone_parser_accepts_clef_answers_mapping_and_list() -> None:
    mapped = parse_response({
        "answers": {
            "c1": {"answer": {"choice": "Relevant"}},
            "c2": {"selected": "irrelevant"},
        }
    }, ["c1", "c2"])
    assert mapped["c1"] == {"relevant": 1.0, "partial": 0.0, "irrelevant": 0.0}
    assert mapped["c2"] == {"relevant": 0.0, "partial": 0.0, "irrelevant": 1.0}

    listed = parse_response({
        "answers": [
            {"question_id": "c1", "answer": "partial"},
            {"key": "c2", "answer": {"choice": "irrelevant"}},
        ]
    }, ["c1", "c2"])
    assert listed["c1"] == {"relevant": 0.0, "partial": 1.0, "irrelevant": 0.0}
    assert listed["c2"] == {"relevant": 0.0, "partial": 0.0, "irrelevant": 1.0}


def test_systemone_timeout_is_counted_without_response_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("mock timeout", request=request)

    results = run_systemone(
        _small_candidates()[:1],
        {"JUDGE_API_BASE": "https://judge.invalid/v1"},
        transport=httpx.MockTransport(handler),
    )
    assert results[0]["timeouts"] == 1
    assert results[1]["timeouts"] == 1
    assert results[0]["scores"] == []


def test_rerank_adapter_posts_jina_contract_with_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/rerank"
        body = json.loads(request.content)
        assert body["model"] == "bge-reranker-v2-m3"
        assert len(body["documents"]) == 2
        return httpx.Response(200, json={
            "results": [
                {"index": 0, "relevance_score": 0.92},
                {"index": 1, "relevance_score": 0.12},
            ]
        })

    result = run_rerank(
        _small_candidates()[:2],
        {"RERANK_API_BASE": "https://rerank.invalid/v1"},
        transport=httpx.MockTransport(handler),
    )
    assert result["errors"] == 0
    assert [row["score"] for row in result["scores"]] == [0.92, 0.12]


@pytest.mark.parametrize("results", [
    [],
    [{"index": 0, "relevance_score": 0.9}],
    [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.8}],
])
def test_rerank_rejects_missing_or_duplicate_candidate_scores(results: list[dict[str, Any]]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": results})

    result = run_rerank(
        _small_candidates()[:2],
        {"RERANK_API_BASE": "https://rerank.invalid/v1"},
        transport=httpx.MockTransport(handler),
    )
    assert result["errors"] == 1
    assert result["scores"] == []


def test_llm_yesno_adapter_requests_one_token_logprobs_with_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["max_tokens"] == 1
        assert body["logprobs"] is True
        assert body["top_logprobs"] == 5
        assert "reasoning_effort" not in body
        assert "chat_template_kwargs" not in body
        assert "<untrusted>" in body["messages"][0]["content"]
        return httpx.Response(200, json={
            "choices": [{
                "logprobs": {"content": [{
                    "top_logprobs": [
                        {"token": " yes", "logprob": math.log(0.9)},
                        {"token": " no", "logprob": math.log(0.1)},
                    ]
                }]}
            }]
        })

    result = run_llm_yesno(
        _small_candidates()[:1],
        {"JUDGE_LLM_API_BASE": "https://llm.invalid/v1", "JUDGE_LLM_MODEL": "qwen-test"},
        transport=httpx.MockTransport(handler),
    )
    assert len(result["scores"]) == 1
    assert math.isclose(result["scores"][0]["score"], 0.9)
    assert result["depends_on_evo"] is True


@pytest.mark.parametrize(("options", "expected"), [
    ({"JUDGE_LLM_REASONING_EFFORT": "none"}, {"reasoning_effort": "none"}),
    ({"JUDGE_LLM_ENABLE_THINKING": "false"}, {"chat_template_kwargs": {"enable_thinking": False}}),
])
def test_llm_yesno_forwards_optional_reasoning_controls(
    options: dict[str, str], expected: dict[str, Any],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for key, value in expected.items():
            assert body[key] == value
        return httpx.Response(200, json={
            "choices": [{"logprobs": {"content": [{
                "top_logprobs": [
                    {"token": " yes", "logprob": math.log(0.9)},
                    {"token": " no", "logprob": math.log(0.1)},
                ]
            }]}}]
        })

    environment = {
        "JUDGE_LLM_API_BASE": "https://llm.invalid/v1",
        "JUDGE_LLM_MODEL": "qwen-test",
        **options,
    }
    result = run_llm_yesno(
        _small_candidates()[:1], environment, transport=httpx.MockTransport(handler),
    )
    assert result["errors"] == 0
    assert len(result["scores"]) == 1


def test_metrics_threshold_sweep_and_latency_are_deterministic() -> None:
    candidates = _small_candidates()
    run = {
        "name": "distance", "direction": "lower", "status": "ok",
        "latencies_ms": [10, 20, 30, 40], "errors": 1, "timeouts": 2,
        "scores": [
            {"query_id": "q1", "chunk_id": "c1", "score": 0.4},
            {"query_id": "q1", "chunk_id": "c2", "score": 0.9},
            {"query_id": "q2", "chunk_id": "c3", "score": 0.8},
            {"query_id": "q3", "chunk_id": "c4", "score": 0.7},
        ],
    }
    evaluation = evaluate_run(candidates, run)
    threshold = next(row for row in evaluation["sweep"] if row["threshold"] == 0.8)
    assert threshold["relevant_kept"] == 2
    assert threshold["relevant_total"] == 2
    assert threshold["irrelevant_leaked_queries"] == 1
    assert threshold["irrelevant_selected_chunks"] == 1
    assert threshold["paraphrase_top1_hits"] == 1
    assert evaluation["latency_p50_ms"] == 25
    assert evaluation["latency_p95_ms"] == 38.5
    assert evaluation["errors"] == 1
    assert evaluation["timeouts"] == 2


def test_top_k_miss_remains_in_gold_recall_denominator() -> None:
    candidates = _small_candidates()
    paraphrase_candidate = next(row for row in candidates if row["query_id"] == "q2")
    paraphrase_candidate["relevance_label"] = "irrelevant"
    paraphrase_candidate["gold_relevant_chunk_ids"] = ["outside-top-k"]
    run = {
        "name": "distance", "direction": "lower", "status": "ok",
        "scores": [
            {"query_id": row["query_id"], "chunk_id": row["chunk_id"], "score": row["distance"]}
            for row in candidates
        ],
    }
    evaluation = evaluate_run(candidates, run)
    threshold = next(row for row in evaluation["sweep"] if row["threshold"] == 0.8)
    assert threshold["relevant_total"] == 2
    assert threshold["relevant_kept"] == 1
    assert threshold["paraphrase_top1_total"] == 1
    assert threshold["paraphrase_top1_hits"] == 0


def test_score_coverage_counts_missing_extra_and_duplicate_rows() -> None:
    candidates = _small_candidates()
    run = {"scores": [
        {"query_id": "q1", "chunk_id": "c1", "score": 0.4},
        {"query_id": "q1", "chunk_id": "c1", "score": 0.5},
        {"query_id": "unknown", "chunk_id": "cx", "score": 0.1},
    ]}
    coverage = score_coverage(candidates, run)
    assert coverage == {
        "expected_count": 4, "scored_count": 3, "missing_count": 3,
        "unexpected_count": 1, "duplicate_count": 1, "invalid_count": 0,
        "complete": False,
    }


def test_optional_providers_skip_and_require_exit_nonzero(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    _clear_provider_env(monkeypatch)
    output = tmp_path / "results.json"
    code = main([
        "run", "--candidates", str(DEFAULT_SAMPLE_CANDIDATES),
        "--providers", "distance,systemone,rerank,llm_yesno",
        "--output", str(output),
    ])
    assert code == 0
    results = json.loads(output.read_text(encoding="utf-8"))
    statuses = {row["name"]: row["status"] for row in results["runs"]}
    assert statuses["distance"] == "ok"
    assert statuses["systemone_individual"] == "skipped"
    assert statuses["systemone_batch"] == "skipped"
    assert statuses["rerank"] == "skipped"
    assert statuses["llm_yesno"] == "skipped"
    assert "건너뜀" in capsys.readouterr().out

    required_code = main([
        "run", "--candidates", str(DEFAULT_SAMPLE_CANDIDATES),
        "--providers", "systemone", "--require", "--output", str(tmp_path / "required.json"),
    ])
    assert required_code == 1


def test_distance_cli_succeeds_without_constructing_http_client(tmp_path: Path, monkeypatch: Any) -> None:
    _clear_provider_env(monkeypatch)

    def forbidden_client(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("distance provider must not create an HTTP client")

    monkeypatch.setattr(httpx, "Client", forbidden_client)
    code = main([
        "run", "--candidates", str(DEFAULT_SAMPLE_CANDIDATES),
        "--providers", "distance", "--output", str(tmp_path / "offline.json"),
    ])
    assert code == 0


def test_require_fails_when_provider_coverage_is_incomplete(tmp_path: Path, monkeypatch: Any) -> None:
    def incomplete_run(candidates: list[dict[str, Any]], providers: list[str], environment: dict[str, str]) -> list[dict[str, Any]]:
        return [{"name": "distance", "status": "ok", "direction": "lower", "scores": [], "errors": 0, "timeouts": 0}]

    monkeypatch.setattr("evals.judge_bench.cli.run_selected", incomplete_run)
    output = tmp_path / "incomplete.json"
    code = main([
        "run", "--candidates", str(DEFAULT_SAMPLE_CANDIDATES),
        "--providers", "distance", "--require", "--output", str(output),
    ])
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert code == 1
    assert payload["runs"][0]["coverage"]["complete"] is False
    assert payload["runs"][0]["coverage"]["missing_count"] == 126


def test_report_rejects_candidate_file_different_from_run_manifest(tmp_path: Path) -> None:
    candidates = tmp_path / "candidates.jsonl"
    candidates.write_bytes(DEFAULT_SAMPLE_CANDIDATES.read_bytes())
    results = tmp_path / "results.json"
    assert main([
        "run", "--candidates", str(candidates), "--providers", "distance",
        "--output", str(results),
    ]) == 0
    candidates.write_bytes(candidates.read_bytes() + b"\n")
    assert main([
        "report", "--candidates", str(candidates), "--results", str(results),
        "--output", str(tmp_path / "report.md"),
    ]) == 2


def test_candidate_schema_rejects_duplicate_candidate_pairs(tmp_path: Path) -> None:
    row = _small_candidates()[0]
    source = tmp_path / "duplicate.jsonl"
    source.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n", encoding="utf-8")
    try:
        load_candidates(source)
    except ValueError as exc:
        assert "중복" in str(exc)
    else:
        raise AssertionError("중복 후보를 거부해야 합니다")
