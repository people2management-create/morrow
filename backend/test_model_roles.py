"""D6-model-roles acceptance tests: judge/verifier profiles, openai style, date line.

Only fake transports (``httpx.MockTransport``), a fixed clock, and an isolated
SQLite file are used; nothing here calls a real model server.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app import config
from app.services import judge_client, metrics, rag_judge, verifier
from app.services.verifier import VerifyEvidence, VerifyRequest, make_judge_verifier
from app.shared import ChatInput
from app.tools import builtin
from app.routers import chat as chat_routes
from test_main import make_client, signup

ROLE_KEYS = (
    "JUDGE_API_BASE",
    "JUDGE_MODEL",
    "JUDGE_API_KEY",
    "JUDGE_TIMEOUT_SECONDS",
    "JUDGE_ENDPOINT_STYLE",
    "VERIFIER_API_BASE",
    "VERIFIER_MODEL",
    "VERIFIER_API_KEY",
    "VERIFIER_ENDPOINT_STYLE",
    "VERIFIER_TIMEOUT_SECONDS",
    "SYSTEM_PROMPT_INCLUDE_DATE",
    "APP_TIMEZONE",
)


@pytest.fixture(autouse=True)
def isolated_roles(monkeypatch):
    """Start every test from the pre-D6 environment and a fresh shared circuit."""
    for key in ROLE_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())


def _judge_payload(contradiction: str = "irrelevant", support: str = "relevant") -> dict[str, object]:
    def distribution(selected: str) -> dict[str, float]:
        return {label: 0.9 if label == selected else 0.05 for label in ("relevant", "partial", "irrelevant")}

    return {
        "answers": {
            "contradiction": {"answer": {"probabilities": distribution(contradiction)}},
            "support": {"answer": {"probabilities": distribution(support)}},
        }
    }


def _chat_completion(content: str) -> dict[str, object]:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def _verifier_request() -> VerifyRequest:
    return VerifyRequest("q", "a", (VerifyEvidence("e1", "document", "evidence"),))


# --- 1. keys unset: byte-for-byte pre-D6 regression -------------------------


def test_defaults_keep_systemone_path_model_key_and_timeout(monkeypatch):
    monkeypatch.setenv("RAG_JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setenv("RAG_JUDGE_MODEL", "clef-flash")
    monkeypatch.setenv("RAG_JUDGE_API_KEY", "synthetic-key")
    monkeypatch.setenv("RAG_JUDGE_TIMEOUT", "7")
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(url=str(request.url), headers=dict(request.headers), body=json.loads(request.content))
        return httpx.Response(200, json=_judge_payload(), request=request)

    result = make_judge_verifier(httpx.MockTransport(handler)).verify(_verifier_request())

    assert result.status == "supported" and result.reason_code == "supported_by_evidence"
    assert captured["url"] == "https://judge.example.invalid/systemone"
    assert captured["body"]["model"] == "clef-flash"
    assert set(captured["body"]) == {"model", "state", "questions"}
    assert captured["headers"]["authorization"] == "Bearer synthetic-key"

    # The role helpers fall back to the existing keys, and the verifier keeps its 3s budget.
    assert config.judge_api_base() == "https://judge.example.invalid"
    assert config.judge_model() == "clef-flash"
    assert config.judge_api_key() == "synthetic-key"
    assert config.judge_timeout() == pytest.approx(7.0)
    assert config.judge_endpoint_style() == "systemone"
    assert config.verifier_api_base() == "https://judge.example.invalid"
    assert config.verifier_model() == "clef-flash"
    assert config.verifier_endpoint_style() == "systemone"
    assert config.verifier_timeout_seconds() == pytest.approx(3.0)


def test_judge_without_any_base_url_fails_closed():
    assert config.judge_api_base() is None
    with pytest.raises(ValueError):
        judge_client.judge_chunk("질문", "후보 문단")


# --- 2. openai endpoint style ----------------------------------------------


def test_openai_style_posts_chat_completions_and_parses_same_verdict(monkeypatch):
    monkeypatch.setenv("JUDGE_API_BASE", "https://gemma.example.invalid/v1")
    monkeypatch.setenv("JUDGE_MODEL", "gemma4-26b-a4b")
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "openai")
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(url=str(request.url), body=json.loads(request.content))
        content = "```json\n" + json.dumps(_judge_payload(support="relevant")) + "\n```"
        return httpx.Response(200, json=_chat_completion(content), request=request)

    result = make_judge_verifier(httpx.MockTransport(handler)).verify(_verifier_request())

    assert result.status == "supported"
    assert result.reason_code == "supported_by_evidence"
    assert result.score == pytest.approx(0.9)
    assert captured["url"] == "https://gemma.example.invalid/v1/chat/completions"
    body = captured["body"]
    assert body["model"] == "gemma4-26b-a4b"
    assert body["temperature"] == 0
    assert [message["role"] for message in body["messages"]] == ["system", "user"]
    assert "JSON" in body["messages"][0]["content"]
    user_content = body["messages"][1]["content"]
    assert "<untrusted-data>" in user_content and '"contradiction"' in user_content


def test_openai_style_chunk_judgement_scores_like_systemone(monkeypatch):
    monkeypatch.setenv("JUDGE_API_BASE", "https://gemma.example.invalid/v1")
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "openai")
    monkeypatch.setenv("JUDGE_MODEL", "gemma4-26b-a4b")

    def handler(request: httpx.Request) -> httpx.Response:
        content = json.dumps({"answers": {"c1": {"choice": "partial"}}})
        return httpx.Response(200, json=_chat_completion(content), request=request)

    assert judge_client.judge_chunk("질문", "후보", transport=httpx.MockTransport(handler)) == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("content", "response"),
    [
        ("이건 JSON이 아닙니다", None),
        (json.dumps({"answers": {"contradiction": {"choice": "모름"}}}), None),
        ("", None),
    ],
)
def test_openai_style_bad_payloads_end_as_skipped(monkeypatch, content, response):
    del response
    monkeypatch.setenv("JUDGE_API_BASE", "https://gemma.example.invalid/v1")
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "openai")
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=_chat_completion(content), request=request)
    )

    result = make_judge_verifier(transport).verify(_verifier_request())

    assert result.status == "skipped"
    assert result.reason_code in {"invalid_result", "verifier_error"}


def test_openai_style_timeout_and_5xx_end_as_skipped(monkeypatch):
    monkeypatch.setenv("JUDGE_API_BASE", "https://gemma.example.invalid/v1")
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "openai")

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    timed_out = make_judge_verifier(httpx.MockTransport(timeout_handler)).verify(_verifier_request())
    assert timed_out.status == "skipped" and timed_out.reason_code == "verifier_error"

    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    failing = make_judge_verifier(
        httpx.MockTransport(lambda request: httpx.Response(503, json={}, request=request))
    )
    unavailable = failing.verify(_verifier_request())
    assert unavailable.status == "skipped" and unavailable.reason_code == "verifier_error"

    # The RAG judge records the same failures as a non-ok status instead of a score.
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    outcome = rag_judge._judge_one("질문", {"chunk_id": "c1", "text": "후보"})
    assert outcome.status == "error" and outcome.score is None


# --- 3. verifier timeout bounds and judge inheritance ----------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.4", 3.0),
        ("60.1", 3.0),
        ("0", 3.0),
        ("-1", 3.0),
        ("not-a-number", 3.0),
        ("inf", 3.0),
        ("", 3.0),
        ("0.5", 0.5),
        ("7.5", 7.5),
        ("60", 60.0),
    ],
)
def test_verifier_timeout_bounds(monkeypatch, raw, expected):
    if raw:
        monkeypatch.setenv("VERIFIER_TIMEOUT_SECONDS", raw)
    assert config.verifier_timeout_seconds() == pytest.approx(expected)


def test_make_judge_verifier_uses_configured_budget(monkeypatch):
    monkeypatch.setenv("VERIFIER_TIMEOUT_SECONDS", "7.5")
    adapter = make_judge_verifier()
    assert adapter._timeout_seconds == pytest.approx(7.5)
    monkeypatch.setenv("VERIFIER_TIMEOUT_SECONDS", "0.4")
    assert make_judge_verifier()._timeout_seconds == pytest.approx(3.0)


def test_unknown_endpoint_style_falls_back_to_systemone(monkeypatch):
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "gemini")
    monkeypatch.setenv("VERIFIER_ENDPOINT_STYLE", "also-unknown")
    assert config.judge_endpoint_style() == "systemone"
    assert config.verifier_endpoint_style() == "systemone"


def test_verifier_inherits_judge_settings_until_it_has_its_own(monkeypatch):
    monkeypatch.setenv("JUDGE_API_BASE", "https://judge.example.invalid/v1")
    monkeypatch.setenv("JUDGE_MODEL", "gemma-judge")
    monkeypatch.setenv("JUDGE_ENDPOINT_STYLE", "openai")
    inherited: list[httpx.Request] = []

    def inherited_handler(request: httpx.Request) -> httpx.Response:
        inherited.append(request)
        return httpx.Response(200, json=_chat_completion(json.dumps(_judge_payload())), request=request)

    result = make_judge_verifier(httpx.MockTransport(inherited_handler)).verify(_verifier_request())
    assert result.status == "supported"
    assert inherited[0].url.path == "/v1/chat/completions"
    assert json.loads(inherited[0].content)["model"] == "gemma-judge"
    assert config.verifier_api_base() == "https://judge.example.invalid/v1"
    assert config.verifier_endpoint_style() == "openai"

    monkeypatch.setenv("VERIFIER_API_BASE", "https://verifier.example.invalid")
    monkeypatch.setenv("VERIFIER_MODEL", "verifier-model")
    monkeypatch.setenv("VERIFIER_ENDPOINT_STYLE", "systemone")
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    own: list[httpx.Request] = []

    def own_handler(request: httpx.Request) -> httpx.Response:
        own.append(request)
        return httpx.Response(200, json=_judge_payload(), request=request)

    own_result = make_judge_verifier(httpx.MockTransport(own_handler)).verify(_verifier_request())
    assert own_result.status == "supported"
    assert own[0].url.path == "/systemone"
    assert json.loads(own[0].content)["model"] == "verifier-model"


# --- 4. system prompt date line -------------------------------------------


def _prepare(client, headers, content: str = "안녕하세요"):
    me = client.get("/api/me", headers=headers).json()
    return chat_routes.prepare_chat(ChatInput(content=content), me)


def test_date_line_is_absent_by_default(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)

    ctx = _prepare(client, headers)

    system = ctx["messages"][0]["content"]
    assert system.startswith("당신은 한국어 개인 업무 비서입니다.")
    assert "현재 시각:" not in system


def test_date_line_flag_adds_exact_kst_line(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("SYSTEM_PROMPT_INCLUDE_DATE", "1")
    monkeypatch.setattr(config, "_utcnow", lambda: datetime(2026, 12, 9, 5, 5, tzinfo=timezone.utc))

    ctx = _prepare(client, headers)

    lines = ctx["messages"][0]["content"].split("\n")
    assert lines[0] == "현재 시각: 2026-12-09(수) 14:05 KST(Asia/Seoul)"
    assert lines[1].startswith("당신은 한국어 개인 업무 비서입니다.")


def test_invalid_timezone_falls_back_to_seoul(monkeypatch):
    monkeypatch.setenv("APP_TIMEZONE", "Mars/Olympus")
    monkeypatch.setattr(config, "_utcnow", lambda: datetime(2026, 12, 9, 5, 5, tzinfo=timezone.utc))
    assert config.app_timezone() == "Asia/Seoul"
    assert config.current_time_line().endswith("14:05 KST(Asia/Seoul)")

    monkeypatch.setenv("APP_TIMEZONE", "")
    assert config.app_timezone() == "Asia/Seoul"


def test_valid_alternate_timezone_is_used_in_line_and_tool(monkeypatch):
    monkeypatch.setenv("APP_TIMEZONE", "Asia/Tokyo")
    monkeypatch.setattr(config, "_utcnow", lambda: datetime(2026, 12, 9, 5, 5, tzinfo=timezone.utc))
    assert config.current_time_line() == "현재 시각: 2026-12-09(수) 14:05 JST(Asia/Tokyo)"

    result = builtin._run_current_time(None, {})
    assert result.ok and result.content["timezone"] == "Asia/Tokyo"

    monkeypatch.setenv("APP_TIMEZONE", "Asia/Seoul")
    default = builtin._run_current_time(None, {})
    assert default.content["timezone"] == "Asia/Seoul"
    assert default.summary.startswith("현재 서울 시각은 ")


# --- 5. metrics record the role's model name, never the host ---------------


def test_metrics_record_role_and_model_names_only(monkeypatch):
    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(rag_judge, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setenv("JUDGE_MODEL", "gemma-judge")
    monkeypatch.setenv("VERIFIER_MODEL", "gemma-verifier")

    rag_judge._record_chunk_metrics(
        "user-id",
        [rag_judge._ChunkOutcome(chunk_id="c1", status="ok", latency_ms=5, score=0.9)],
    )
    job = verifier._ShadowJob(
        user_id="user-id",
        conversation_id="conversation-id",
        request=VerifyRequest("q", "a", ()),
        memory_ids=(),
    )
    verifier._record_shadow_call(
        job,
        verifier.VerifyResult(status="supported", score=1.0, reason_code="supported_by_evidence"),
        (VerifyEvidence("e1", "document", "evidence"),),
        latency_ms=7,
    )

    assert [entry["purpose"] for entry in recorded] == ["rag_judge", "verify"]
    assert [entry["model"] for entry in recorded] == ["gemma-judge", "gemma-verifier"]
    assert all("http" not in json.dumps(entry, ensure_ascii=False) for entry in recorded)
