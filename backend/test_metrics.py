from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
import search_providers
from app import config, shared
from app.database import init_db
from app.services import agent_loop, embeddings, metrics
from app.tools.base import ToolRegistry


def make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "metrics.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    init_db()
    return TestClient(api.app)


def signup(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_metric_helpers_and_recording_never_store_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "metrics.sqlite3")
    init_db()
    assert metrics.latency_summary([10, 20, 30, 40]) == {"p50_ms": 20.0, "p95_ms": 40.0}
    metrics.record_llm_call(model="fake", purpose="chat", total_ms=12, prompt="개인 원문 비밀")
    with sqlite3.connect(config.DB_PATH) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(llm_calls)")}
        assert "prompt" not in columns
        row = conn.execute("SELECT model,purpose,total_ms,error FROM llm_calls").fetchone()
    assert row == ("fake", "chat", 12, None)


def test_recording_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(metrics, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    metrics.record_llm_call(prompt="never raises")


def test_recording_normalizes_provider_counts_and_durations(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "normalized.sqlite3")
    init_db()
    metrics.record_llm_call(
        prompt_tokens="not-a-count", completion_tokens=-1, ttft_ms=-2, total_ms="42",
        prompt="a" * 12, completion="b" * 8,
    )
    with sqlite3.connect(config.DB_PATH) as conn:
        row = conn.execute(
            "SELECT prompt_tokens,completion_tokens,ttft_ms,total_ms FROM llm_calls"
        ).fetchone()
    assert row == (3, 2, None, 42)


def test_metrics_endpoint_is_admin_only_health_is_boolean_and_aggregates(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    user_headers = signup(client, "metrics-user@example.com")
    assert client.get("/api/admin/metrics", headers=user_headers).status_code == 403
    with api.get_db() as conn:
        user = conn.execute("SELECT id FROM users WHERE email=?", ("metrics-user@example.com",)).fetchone()
        user_id = user["id"]
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (user_id,))
        created_at = datetime.now(timezone.utc).isoformat()
        for call_id, model, total_ms, ttft_ms, prompt_tokens, completion_tokens, status in (
            ("search-ok", "chat-model", 100, 50, 4, 2, "ok"),
            ("search-error", "search-model", 200, 150, 6, 3, "error"),
        ):
            conn.execute(
                "INSERT INTO llm_calls(id,model,purpose,total_ms,ttft_ms,prompt_tokens,completion_tokens,status,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (call_id, model, "search_provider:fake", total_ms, ttft_ms, prompt_tokens, completion_tokens, status,
                 "PRIVATE-ERROR-MUST-NOT-LEAK" if status == "error" else None, created_at),
            )
        for call_id, status in (("tool-ok", "ok"), ("tool-error", "error")):
            conn.execute(
                "INSERT INTO tool_calls(id,user_id,tool,args_json,result_summary,status,created_at) VALUES(?,?,?,?,?,?,?)",
                (call_id, user_id, "fake_tool", "{}", "synthetic", status, created_at),
            )

    response = client.get("/api/admin/metrics", headers=user_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["range"] == "7d"
    assert payload["calls"] == 2
    assert payload["latency"] == {"p50_ms": 100.0, "p95_ms": 200.0}
    assert payload["ttft"] == {"p50_ms": 50.0, "p95_ms": 150.0}
    assert payload["token_usage"] == {
        "calls_with_usage": 2,
        "prompt_tokens_total": 10,
        "completion_tokens_total": 5,
    }
    assert payload["error_rate"] == 0.5
    assert payload["models"] == {
        "chat-model": {
            "calls": 1,
            "latency": {"p50_ms": 100.0, "p95_ms": 100.0},
            "token_usage": {
                "calls_with_usage": 1,
                "prompt_tokens_total": 4,
                "completion_tokens_total": 2,
            },
            "successes": 1,
            "success_rate": 1.0,
        },
        "search-model": {
            "calls": 1,
            "latency": {"p50_ms": 200.0, "p95_ms": 200.0},
            "token_usage": {
                "calls_with_usage": 1,
                "prompt_tokens_total": 6,
                "completion_tokens_total": 3,
            },
            "successes": 0,
            "success_rate": 0.0,
        },
    }
    assert "PRIVATE-ERROR-MUST-NOT-LEAK" not in json.dumps(payload)
    assert payload["search_providers"]["fake"] == {
        "calls": 2,
        "latency": {"p50_ms": 100.0, "p95_ms": 200.0},
        "error_rate": 0.5,
    }
    assert payload["tools"]["fake_tool"]["success_rate"] == 0.5
    assert payload["tools"]["fake_tool"]["statuses"] == {"error": 1, "ok": 1}
    clamped = client.get("/api/admin/metrics?range=999d", headers=user_headers)
    assert clamped.status_code == 200
    assert clamped.json()["range"] == "365d"

    health = client.get("/api/health").json()
    assert set(health) == {"model_reachable", "search_reachable", "embeddings_reachable", "vector_store_available"}
    assert all(isinstance(value, bool) for value in health.values())
    assert not any(key in json.dumps(health) for key in ("http://", "https://"))


def test_migration_0010_is_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "migration.sqlite3")
    init_db()
    with sqlite3.connect(config.DB_PATH) as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=10").fetchone() == (1,)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='llm_calls'").fetchone() == (1,)


def test_agent_model_requests_record_usage_and_stream_ttft(monkeypatch):
    recorded = []
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setenv("OPENAI_API_BASE", "https://model.example.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")

    def dispatch(request):
        body = json.loads(request.content)
        if any(message.get("content") == "fail" for message in body["messages"]):
            return httpx.Response(503, json={}, request=request)
        if body.get("stream"):
            content = (
                'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":1}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=content, request=request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 1},
            },
            request=request,
        )

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        non_stream = agent_loop._request_completion(client, messages, ToolRegistry(), stream=False)
        assert non_stream["content"] == "hello"
        assert recorded[-1]["status"] == "ok"
        assert recorded[-1]["prompt_tokens"] == 8
        assert recorded[-1]["completion_tokens"] == 1

        stream_events = list(agent_loop._request_stream_completion(client, messages, ToolRegistry()))
        assert any(event.get("event") == "delta" for event in stream_events)
        assert stream_events[-1]["event"] == "complete"
        assert recorded[-1]["status"] == "ok"
        assert recorded[-1]["prompt_tokens"] == 9
        assert recorded[-1]["completion_tokens"] == 1
        assert recorded[-1]["ttft_ms"] is not None

        with pytest.raises(httpx.HTTPStatusError):
            agent_loop._request_completion(
                client, [{"role": "user", "content": "fail"}], ToolRegistry(), stream=False
            )
        assert recorded[-1]["status"] == "error"
        assert recorded[-1]["error"] == "HTTPStatusError"


def test_shared_stream_metrics_and_dispatch_are_fail_open(monkeypatch):
    recorded = []
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setattr(shared, "model_configured", lambda: True)
    monkeypatch.setattr(
        shared,
        "_model_request",
        lambda *_args, **_kwargs: (
            "https://model.example.com/v1/chat/completions",
            {},
            {"model": "fake-model"},
        ),
    )

    @contextmanager
    def fake_stream(*_args, **_kwargs):
        request = httpx.Request("POST", "https://model.example.com/v1/chat/completions")
        content = (
            'data: {"choices":[{"delta":{"content":"streamed"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n'
            "data: [DONE]\n\n"
        )
        yield httpx.Response(200, content=content, request=request)

    monkeypatch.setattr(shared.httpx, "stream", fake_stream)
    messages = [{"role": "user", "content": "hello"}]
    assert "".join(shared.stream_model(messages)) == "streamed"
    assert recorded[-1]["purpose"] == "chat"
    assert recorded[-1]["status"] == "ok"
    assert recorded[-1]["prompt_tokens"] == 5
    assert recorded[-1]["completion_tokens"] == 1
    assert recorded[-1]["ttft_ms"] is not None

    monkeypatch.setattr(metrics, "record_llm_call", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("metrics down")))
    assert "".join(shared.stream_model(messages)) == "streamed"


def test_embedding_provider_metrics_capture_failure_and_fail_open(monkeypatch):
    recorded = []
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embed.example.com/v1")
    monkeypatch.setenv("EMBEDDINGS_MODEL", "fake-embedding")
    monkeypatch.setenv("EMBEDDINGS_DIM", "3")
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())

    def success(*_args, **_kwargs):
        request = httpx.Request("POST", "https://embed.example.com/v1/embeddings")
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"prompt_tokens": 4},
            },
            request=request,
        )

    monkeypatch.setattr(embeddings.httpx, "post", success)
    assert embeddings.embed_texts(["synthetic query"], purpose="query") == [[0.1, 0.2, 0.3]]
    assert recorded[-1]["purpose"] == "embed:query"
    assert recorded[-1]["status"] == "ok"
    assert recorded[-1]["prompt_tokens"] == 4

    def failure(*_args, **_kwargs):
        request = httpx.Request("POST", "https://embed.example.com/v1/embeddings")
        return httpx.Response(503, request=request)

    monkeypatch.setattr(embeddings.httpx, "post", failure)
    assert embeddings.embed_texts(["synthetic query"]) is None
    assert recorded[-1]["status"] == "error"
    assert recorded[-1]["error"] == "HTTPStatusError"

    monkeypatch.setattr(metrics, "record_llm_call", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("metrics down")))
    monkeypatch.setattr(embeddings.httpx, "post", success)
    assert embeddings.embed_texts(["synthetic query"]) == [[0.1, 0.2, 0.3]]


def test_search_provider_metrics_are_fail_open(monkeypatch):
    recorded = []
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    monkeypatch.setitem(
        search_providers.PROVIDERS,
        "fake",
        lambda *_args: [{"title": "synthetic", "url": "https://example.com", "snippet": "fixture"}],
    )
    expected = [{"title": "synthetic", "url": "https://example.com", "snippet": "fixture"}]
    assert search_providers._run_provider_timed("fake", "query", 1, 1.0) == expected
    assert recorded[-1]["purpose"] == "search_provider:fake"
    assert recorded[-1]["status"] == "ok"

    monkeypatch.setattr(metrics, "record_llm_call", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("metrics down")))
    assert search_providers._run_provider_timed("fake", "query", 1, 1.0) == expected
