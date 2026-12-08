from __future__ import annotations

import csv
import json
from pathlib import Path

import httpx
import pytest

import evals.run as eval_run
from evals.llm_client import (
    EvalClientConfig,
    EvalClientConfigError,
    EvalJudgeClient,
    EvalJudgeConfig,
    EvalRequestError,
    OpenAICompatibleClient,
)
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


def _rubric_case(case_id: str = "judge-1") -> dict:
    return {
        "id": case_id,
        "category": "합성 판정",
        "question": "합성 일정에 관해 알려주세요.",
        "expected": "일정 확인이 필요합니다.",
        "checks": {"contains": ["일정"]},
        "rubric": {
            "criteria": [
                {"id": "mentions_schedule", "description": "일정을 언급한다", "keywords": [["일정"]]},
                {"id": "mentions_check", "description": "확인이 필요함을 말한다", "keywords": [["확인"]]},
            ],
            "forbidden": [
                {"id": "claims_changed", "description": "변경 완료를 주장한다", "keywords": [["변경 완료"]]}
            ],
        },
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
            "scorer",
            "correct",
            "passed",
            "reason",
            "latency_ms",
            "judge_latency_ms",
            "keyword_passed",
            "rubric_passed",
            "judge_passed",
        ]
        rows = list(reader)
    assert rows[0]["provider"] == "openai"
    assert rows[0]["passed"] == "True"


def test_default_cli_stays_fake_and_does_not_build_a_real_client(tmp_path, monkeypatch, capsys):
    def unexpected_real_client(cls):
        raise AssertionError("default provider must not read real-model settings")

    def unexpected_judge(cls):
        raise AssertionError("default scorer must not read judge settings")

    monkeypatch.setattr(OpenAICompatibleClient, "from_env", classmethod(unexpected_real_client))
    monkeypatch.setattr(EvalJudgeClient, "from_env", classmethod(unexpected_judge))
    output = tmp_path / "fake.csv"
    assert eval_run.main(["--csv", str(output)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "[FAKE: 정확도 의미 없음]"
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 101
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


def test_chat_judge_parses_per_criterion_votes_without_leaking_key_or_payload():
    secret = "judge-test-key"
    seen = []
    case = _rubric_case()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {secret}"
        assert body["model"] == "synthetic-judge"
        assert "tools" not in body
        evaluation = json.loads(body["messages"][-1]["content"])
        assert evaluation["question"] == case["question"]
        assert evaluation["answer"] == case["expected"]
        return _completion(
            json.dumps(
                {
                    "criteria": {"mentions_schedule": "yes", "mentions_check": True},
                    "forbidden": {"claims_changed": "no"},
                }
            )
        )

    client = EvalJudgeClient(
        "http://127.0.0.1/v1",
        "synthetic-judge",
        api_key=secret,
        timeout=1,
        transport=httpx.MockTransport(handler),
    )
    try:
        rows = run("fake", [case], scorer="judge", judge_client=client)
    finally:
        client.close()

    assert len(seen) == 1
    assert rows[0]["passed"] is True and rows[0]["judge_passed"] is True
    assert rows[0]["reason"] == "judge passed"
    assert secret not in repr(rows)
    assert case["question"] not in repr(rows)


def test_systemone_judge_builds_isolated_state_and_maps_choice_answers():
    case = _rubric_case()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert request.url.path == "/v1/systemone"
        assert body["model"] == "synthetic-systemone"
        assert "<untrusted>" in body["state"] and "</untrusted>" in body["state"]
        assert set(body["questions"]) == {"c1", "c2", "f1"}
        return httpx.Response(
            200,
            json={
                "answers": {
                    "c1": {"choice": "yes"},
                    "c2": {"choice": "충족"},
                    "f1": {"choice": "no"},
                }
            },
        )

    client = EvalJudgeClient(
        "http://127.0.0.1/v1",
        "synthetic-systemone",
        timeout=1,
        kind="systemone",
        transport=httpx.MockTransport(handler),
    )
    try:
        result = client.score(case, case["expected"])
    finally:
        client.close()

    assert len(seen) == 1
    assert result == {
        "criteria": {"mentions_schedule": True, "mentions_check": True},
        "forbidden": {"claims_changed": False},
    }


def test_judge_timeout_http_and_malformed_response_fail_only_their_rows():
    secret = "never-log-this-token"
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout(f"private endpoint {secret}", request=request)
        if attempts == 2:
            return httpx.Response(503, text=f"temporary {secret}")
        return _completion("not-json")

    client = EvalJudgeClient(
        "http://127.0.0.1/v1",
        "synthetic-judge",
        timeout=1,
        transport=httpx.MockTransport(handler),
    )
    try:
        rows = run(
            "fake",
            [_rubric_case("timeout"), _rubric_case("http-error"), _rubric_case("malformed")],
            scorer="judge",
            judge_client=client,
        )
    finally:
        client.close()

    assert attempts == 3
    assert [row["passed"] for row in rows] == [False, False, False]
    assert [row["reason"] for row in rows] == [
        "판정 요청 시간 초과",
        "판정 요청 실패 (HTTP 503)",
        "판정 응답 형식이 올바르지 않습니다",
    ]
    assert all(secret not in repr(row) for row in rows)
    assert all(row["judge_latency_ms"] >= 0 for row in rows)


def test_judge_configuration_skips_when_missing_and_rejects_invalid_values(monkeypatch):
    for name in ("EVAL_JUDGE_API_BASE", "EVAL_JUDGE_MODEL", "EVAL_JUDGE_API_KEY", "EVAL_JUDGE_KIND"):
        monkeypatch.delenv(name, raising=False)
    assert EvalJudgeConfig.from_env() is None

    monkeypatch.setenv("EVAL_JUDGE_API_BASE", "http://127.0.0.1/v1?secret=not-logged")
    monkeypatch.setenv("EVAL_JUDGE_MODEL", "synthetic-judge")
    with pytest.raises(EvalClientConfigError, match="/v1") as exc:
        EvalJudgeConfig.from_env()
    assert "secret" not in str(exc.value)

    monkeypatch.setenv("EVAL_JUDGE_API_BASE", "http://127.0.0.1/v1")
    monkeypatch.setenv("EVAL_JUDGE_KIND", "unknown")
    with pytest.raises(EvalClientConfigError, match="EVAL_JUDGE_KIND"):
        EvalJudgeConfig.from_env()

    monkeypatch.setenv("EVAL_JUDGE_KIND", "systemone")
    monkeypatch.setenv("EVAL_TIMEOUT", "nan")
    with pytest.raises(EvalClientConfigError, match="EVAL_TIMEOUT"):
        EvalJudgeConfig.from_env()


def test_judge_cli_skips_unconfigured_without_network_and_marks_csv(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(EvalJudgeClient, "from_env", classmethod(lambda cls: None))
    output = tmp_path / "judge-skip.csv"
    assert eval_run.main(["--scorer", "judge", "--csv", str(output)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "[JUDGE: 설정 없음, 판정 생략]" in lines
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 101
    assert all(row["passed"] == "" and row["judge_passed"] == "" for row in rows)


def test_judge_client_rejects_empty_rubric_before_sending_request():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        raise AssertionError("invalid rubric must be rejected before HTTP")

    client = EvalJudgeClient(
        "http://127.0.0.1/v1",
        "synthetic-judge",
        timeout=1,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(EvalRequestError, match="판정 루브릭"):
            client.score({"rubric": {"criteria": [], "forbidden": []}}, "합성 답변")
    finally:
        client.close()
    assert seen == []
