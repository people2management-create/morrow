from __future__ import annotations
import json
import sqlite3
from fastapi.testclient import TestClient
import main as api
from app import config
from app.database import init_db
from app.services import metrics

def make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "metrics.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    init_db()
    return TestClient(api.app)

def signup(client, email):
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

def test_metrics_endpoint_is_admin_only_and_health_has_booleans(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    user_headers = signup(client, "metrics-user@example.com")
    assert client.get("/api/admin/metrics", headers=user_headers).status_code == 403
    with api.get_db() as conn:
        conn.execute("UPDATE users SET role='admin' WHERE email=?", ("metrics-user@example.com",))
    assert client.get("/api/admin/metrics", headers=user_headers).status_code == 200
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
