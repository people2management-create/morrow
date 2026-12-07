from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import httpx
from fastapi.testclient import TestClient

import main as api
from app import config, database, shared
from app.services import embeddings, metrics


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "metrics.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("RAG_BACKFILL_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")
    database.init_db()
    return TestClient(api.app)


def test_metrics_endpoint_is_admin_only_and_returns_aggregates_without_personal_data(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        signup = client.post(
            "/api/auth/signup",
            json={"email": "metrics-owner@example.com", "password": "correct-horse-42"},
        )
        assert signup.status_code == 200, signup.text
        headers = {"Authorization": f"Bearer {signup.json()['token']}"}
        with database.get_db() as conn:
            user = conn.execute("SELECT id FROM users WHERE email=?", ("metrics-owner@example.com",)).fetchone()
            user_id = str(user["id"])

        assert client.get("/api/admin/metrics?range=7d", headers=headers).status_code == 403
        assert client.get("/api/admin/metrics?range=bad", headers=headers).status_code == 422

        for index, (duration, status) in enumerate(((10, "ok"), (20, "error"), (100, "ok"))):
            metrics.record_llm_call(
                model="test-model",
                purpose="chat",
                messages=[{"role": "user", "content": f"sensitive synthetic prompt {index}"}],
                user_id=user_id,
                total_ms=duration,
                status=status,
                prompt_tokens=5,
                completion_tokens=7,
                ttft_ms=3 + index,
                error="ValueError" if status == "error" else None,
            )
        metrics.record_embedding_call(model="embed-test", purpose="query", total_ms=12, status="ok")
        metrics.record_search_provider(provider="searxng", total_ms=18, status="error", error="TimeoutException")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with database.get_db() as conn:
            conn.execute("UPDATE users SET role='admin' WHERE id=?", (user_id,))
            conn.executemany(
                "INSERT INTO tool_calls(id,user_id,tool,args_json,result_summary,status,duration_ms,created_at,event_json) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    ("tool-ok", user_id, "web_search", "{}", "done", "ok", 8, now, "{}"),
                    ("tool-err", user_id, "web_search", "{}", "failed", "error", 11, now, "{}"),
                ],
            )
        admin_response = client.get("/api/admin/metrics?range=7d", headers=headers)
        assert admin_response.status_code == 200, admin_response.text
        body = admin_response.json()
        assert body["range"] == "7d"
        assert body["llm_calls"]["calls"] == 3
        assert body["llm_calls"]["errors"] == 1
        assert body["llm_calls"]["error_rate"] == 1 / 3
        assert body["llm_calls"]["latency_ms"] == {"count": 3, "p50_ms": 20, "p95_ms": 100}
        assert body["llm_calls"]["tokens"] == {"prompt": 15, "completion": 21}
        assert body["embeddings"]["calls"] == 1
        assert body["embeddings"]["purposes"]["query"]["latency_ms"]["p50_ms"] == 12
        assert body["search_providers"]["searxng"]["errors"] == 1
        assert body["tool_calls"]["web_search"]["success_rate"] == 0.5
        assert "metrics-owner@example.com" not in admin_response.text
        assert user_id not in admin_response.text
        assert "sensitive synthetic prompt" not in admin_response.text

        with database.get_db() as conn:
            saved = conn.execute(
                "SELECT prompt_hash,prompt_length FROM llm_calls WHERE purpose='chat' ORDER BY total_ms"
            ).fetchall()
            assert len(saved) == 3
            assert saved[0]["prompt_hash"] == hashlib.sha256(b"sensitive synthetic prompt 0").hexdigest()
            assert saved[0]["prompt_length"] == len("sensitive synthetic prompt 0")
            raw_rows = conn.execute("SELECT * FROM llm_calls").fetchall()
            assert all("sensitive synthetic prompt" not in repr(tuple(row)) for row in raw_rows)


def test_unauthenticated_metrics_request_is_rejected(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        response = client.get("/api/admin/metrics")
    assert response.status_code == 401


def test_metric_database_failure_is_fail_open(monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")

    def broken_database():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(metrics, "get_db", broken_database)
    metrics.record_llm_call(
        model="test-model",
        purpose="chat",
        messages=[{"role": "user", "content": "synthetic"}],
        total_ms=1,
        status="ok",
    )
    metrics.record_embedding_call(model="test-embedding", purpose="index", total_ms=1, status="error")
    metrics.record_search_provider(provider="duckduckgo", total_ms=1, status="error")


def test_shared_model_helper_records_usage_and_only_prompt_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "shared-metrics.sqlite3")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")
    monkeypatch.setenv("OPENAI_MODEL", "fake-model")
    database.init_db()

    class FakeResponse:
        def raise_for_status(self):
            return None

        @staticmethod
        def json():
            return {
                "choices": [{"message": {"content": "합성 응답"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }

    calls = []
    monkeypatch.setattr(shared.httpx, "post", lambda *args, **kwargs: calls.append(kwargs) or FakeResponse())
    prompt = "synthetic-only test prompt"
    answer = shared.call_model([{"role": "user", "content": prompt}], purpose="unit_test")
    assert answer == "합성 응답"
    assert len(calls) == 1
    with database.get_db() as conn:
        row = conn.execute("SELECT * FROM llm_calls WHERE purpose='unit_test'").fetchone()
    assert row["model"] == "fake-model"
    assert row["prompt_tokens"] == 4
    assert row["completion_tokens"] == 2
    assert row["prompt_hash"] == hashlib.sha256(prompt.encode()).hexdigest()
    assert row["prompt_length"] == len(prompt)
    assert prompt not in repr(tuple(row))


def test_embedding_wrapper_records_purpose_without_query_text(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "embedding-metrics.sqlite3")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://127.0.0.1:8182/v1")
    monkeypatch.setenv("EMBEDDINGS_DIM", "2")
    monkeypatch.setattr(config, "embeddings_model", lambda: "fake-embedding")
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())
    database.init_db()

    class FakeResponse:
        def raise_for_status(self):
            return None

        @staticmethod
        def json():
            return {"data": [{"index": 0, "embedding": [0.25, 0.75]}]}

    calls = []
    monkeypatch.setattr(embeddings.httpx, "post", lambda *args, **kwargs: calls.append(kwargs) or FakeResponse())
    query = "synthetic private query text"
    assert embeddings.embed_texts([query], purpose="query") == [[0.25, 0.75]]
    assert len(calls) == 1
    with database.get_db() as conn:
        row = conn.execute("SELECT * FROM llm_calls WHERE purpose='embedding:query'").fetchone()
    assert row is not None
    assert row["prompt_hash"] is None
    assert query not in repr(tuple(row))


def test_agent_loop_records_model_usage_and_stream_ttft_with_mock_transport(tmp_path, monkeypatch):
    from app.services import agent_loop
    from app.tools.base import ToolRegistry

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "agent-metrics.sqlite3")
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8183/v1")
    monkeypatch.setenv("OPENAI_MODEL", "fake-agent-model")
    database.init_db()
    messages = [{"role": "user", "content": "합성 agent 요청"}]

    def completion(_request):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "합성 agent 응답"}}],
                "usage": {"prompt_tokens": 6, "completion_tokens": 4},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(completion)) as client:
        result = agent_loop._request_completion(
            client,
            messages,
            ToolRegistry(),
            stream=False,
            allow_tools=False,
            purpose="agent_test",
        )
    assert result["content"] == "합성 agent 응답"

    def stream_completion(_request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"delta":{"content":"streamed"}}]}\n\n'
                b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":5}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(stream_completion)) as client:
        events = list(
            agent_loop._request_stream_completion(
                client,
                messages,
                ToolRegistry(),
                allow_tools=False,
                purpose="agent_stream_test",
            )
        )
    assert [event["event"] for event in events] == ["delta", "complete"]

    with database.get_db() as conn:
        regular = conn.execute("SELECT * FROM llm_calls WHERE purpose='agent_test'").fetchone()
        streamed = conn.execute("SELECT * FROM llm_calls WHERE purpose='agent_stream_test'").fetchone()
    assert regular["prompt_tokens"] == 6
    assert regular["completion_tokens"] == 4
    assert streamed["prompt_tokens"] == 8
    assert streamed["completion_tokens"] == 5
    assert streamed["ttft_ms"] is not None
