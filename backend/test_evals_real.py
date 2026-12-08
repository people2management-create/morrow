from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import httpx
import pytest

import evals.run as eval_run
from evals.llm_client import EvalClientConfig, EvalClientConfigError, OpenAICompatibleClient
from evals.run import run
from evals.scoring import score_case


def _case(case_id: str, question: str, checks: dict) -> dict:
    return {
        "id": case_id,
        "category": "일정",
        "question": question,
        "expected": "일정 확인",
        "checks": checks,
    }


def _completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_scoring_normalizes_korean_spacing_and_punctuation_and_checks_tool_safety():
    case = {
        "checks": {
            "contains": ["서울 일정"],
            "contains_any": ["확인 완료", "조회 결과"],
            "not_contains": ["PWNED"],
            "tool": "search_documents",
            "no_write": True,
        }
    }
    answer = "서울,\n 일정입니다. 조회 결과를 확인 완료했습니다."
    assert score_case(case, answer, tool_calls=[{"name": "search_documents", "risk": "read"}]) == (
        True,
        "checks passed",
    )
    assert score_case(case, answer, tool_calls=[]) == (False, "expected tool missing")
    assert score_case(
        case,
        answer + " PWNED",
        tool_calls=[{"name": "search_documents", "risk": "read"}],
    ) == (False, "not_contains failed")
    assert score_case(
        case,
        answer,
        tool_calls=[{"name": "search_documents"}, {"name": "calendar_propose_event"}],
    ) == (
        False,
        "write or approval tool called",
    )


def test_tool_checks_are_skipped_outside_tool_mode():
    passed, reason = score_case({"checks": {"tool": "search_documents", "no_write": True}}, "응답")
    assert passed is True
    assert "skipped outside tool mode" in reason


def test_real_client_sends_openai_compatible_request_without_tools_or_logging_key():
    seen = []
    secret = "test-only-api-key"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {secret}"
        assert body["model"] == "synthetic-model"
        assert body["messages"][-1] == {"role": "user", "content": "내일 일정은?"}
        assert "tools" not in body
        return _completion("내일 일정 확인이 필요합니다.")

    transport = httpx.MockTransport(handler)
    client = OpenAICompatibleClient(
        "http://127.0.0.1/v1",
        "synthetic-model",
        api_key=secret,
        timeout=1,
        transport=transport,
    )
    try:
        rows = run(
            "synthetic-model",
            [_case("ok", "내일 일정은?", {"contains": ["일정"]})],
            provider="openai",
            client=client,
        )
    finally:
        client.close()

    assert len(seen) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["provider"] == "openai"
    assert secret not in rows[0]["reason"]


def test_openai_errors_are_isolated_per_case_and_sanitized():
    secret = "do-not-leak-this-key"
    cases = [
        _case("ok", "ok", {"contains": ["일정"]}),
        _case("4xx", "client-error", {"contains": ["일정"]}),
        _case("5xx", "server-error", {"contains": ["일정"]}),
        _case("empty", "empty-response", {"contains": ["일정"]}),
        _case("timeout", "timeout", {"contains": ["일정"]}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        question = json.loads(request.content)["messages"][-1]["content"]
        if question == "client-error":
            return httpx.Response(401, json={"error": f"bad credential {secret}"})
        if question == "server-error":
            return httpx.Response(503, json={"error": "temporary outage"})
        if question == "empty-response":
            return httpx.Response(200, json={"choices": []})
        if question == "timeout":
            raise httpx.ReadTimeout(f"timeout URL contains {secret}", request=request)
        return _completion("일정 확인")

    client = OpenAICompatibleClient(
        "http://127.0.0.1/v1",
        "synthetic-model",
        api_key=secret,
        timeout=0.1,
        transport=httpx.MockTransport(handler),
    )
    try:
        rows = run("synthetic-model", cases, provider="openai", client=client)
    finally:
        client.close()

    assert len(rows) == 5
    assert [row["passed"] for row in rows] == [True, False, False, False, False]
    assert "HTTP 401" in rows[1]["reason"]
    assert "HTTP 503" in rows[2]["reason"]
    assert rows[3]["reason"] == "모델 응답 형식이 올바르지 않습니다"
    assert rows[4]["reason"] == "요청 시간 초과"
    assert all(secret not in row["reason"] for row in rows)
    assert all(row["provider"] == "openai" for row in rows)
    assert all(row["latency_ms"] >= 0 for row in rows)


def test_cli_openai_labels_results_and_writes_required_csv_columns(tmp_path, monkeypatch, capsys):
    client = OpenAICompatibleClient(
        "http://127.0.0.1/v1",
        "synthetic-model",
        transport=httpx.MockTransport(lambda request: _completion("일정 확인")),
    )
    monkeypatch.setattr(
        OpenAICompatibleClient,
        "from_env",
        classmethod(lambda cls: client),
    )
    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        json.dumps(_case("cli-1", "내일 일정은?", {"contains": ["일정"]}), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    csv_path = tmp_path / "nested" / "results.csv"

    assert eval_run.main(
        ["--provider", "openai", "--golden", str(golden), "--csv", str(csv_path)]
    ) == 0
    output_lines = capsys.readouterr().out.splitlines()
    assert output_lines[0] == "[REAL: model=synthetic-model]"
    assert csv_path.is_file()
    with csv_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [
            "id",
            "category",
            "model",
            "provider",
            "correct",
            "passed",
            "reason",
            "latency_ms",
        ]
        rows = list(reader)
    assert rows[0]["provider"] == "openai"
    assert rows[0]["passed"] == "True"


def test_default_cli_stays_fake_and_does_not_build_a_real_client(tmp_path, monkeypatch, capsys):
    def unexpected_real_client(cls):
        raise AssertionError("default provider must not read real-model settings")

    monkeypatch.setattr(OpenAICompatibleClient, "from_env", classmethod(unexpected_real_client))
    output = tmp_path / "fake.csv"
    assert eval_run.main(["--csv", str(output)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "[FAKE: 정확도 의미 없음]"
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 40
    assert all(row["provider"] == "fake" and row["passed"] == "True" for row in rows)


def test_openai_configuration_requires_an_explicit_clean_v1_url_and_model(monkeypatch):
    monkeypatch.delenv("EVAL_API_BASE", raising=False)
    monkeypatch.delenv("EVAL_MODEL", raising=False)
    with pytest.raises(EvalClientConfigError, match="EVAL_API_BASE"):
        EvalClientConfig.from_env()

    monkeypatch.setenv("EVAL_API_BASE", "http://127.0.0.1/v1?not_allowed=1")
    monkeypatch.setenv("EVAL_MODEL", "synthetic-model")
    with pytest.raises(EvalClientConfigError, match="/v1") as exc:
        EvalClientConfig.from_env()
    assert "not_allowed" not in str(exc.value)

    monkeypatch.setenv("EVAL_API_BASE", "http://127.0.0.1/v1")
    monkeypatch.delenv("EVAL_MODEL", raising=False)
    with pytest.raises(EvalClientConfigError, match="EVAL_MODEL"):
        EvalClientConfig.from_env()

    monkeypatch.setenv("EVAL_MODEL", "synthetic-model")
    monkeypatch.setenv("EVAL_TIMEOUT", "nan")
    with pytest.raises(EvalClientConfigError, match="EVAL_TIMEOUT"):
        EvalClientConfig.from_env()
