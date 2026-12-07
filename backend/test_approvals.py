from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.routers import calendar as calendar_routes
from app.routers import system as system_routes
from app.services import approvals as approval_service
from app.tools.base import ToolContext
from app.tools.builtin import _insert_approval


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "approvals.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "approvals@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def user_id(client: TestClient, headers: dict[str, str]) -> str:
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = api.hashlib.sha256(token.encode()).hexdigest()
    with api.get_db() as conn:
        return str(conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0])


def insert_approval(
    client: TestClient,
    headers: dict[str, str],
    kind: str,
    payload: dict,
    *,
    approval_id: str,
    status: str = "pending",
    expires_at: str | None = None,
    tool_call_id: str | None = None,
    conversation_id: str | None = None,
    influenced_by_untrusted: bool = False,
) -> str:
    now = api.iso_now()
    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at,"
            "expires_at,tool_call_id,conversation_id,influenced_by_untrusted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                user_id(client, headers),
                kind,
                json.dumps(payload, ensure_ascii=False),
                status,
                f"test-{approval_id}",
                now,
                now,
                expires_at,
                tool_call_id,
                conversation_id,
                int(influenced_by_untrusted),
            ),
        )
    return approval_id


def test_approval_list_and_user_scoped_missing_contract_is_stable(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner = signup(client)
    other = signup(client, "other@example.com")
    approval_id = insert_approval(
        client, owner, "memory.propose", {"content": "오전 집중 시간을 선호함"}, approval_id="list-memory"
    )

    listed = client.get("/api/approvals", headers=owner)
    assert listed.status_code == 200
    item = next(row for row in listed.json() if row["id"] == approval_id)
    assert item["kind"] == "memory.propose"
    assert item["status"] == "pending"
    assert item["payload"] == {"content": "오전 집중 시간을 선호함"}
    assert item["result"] == {}
    assert item["created_at"]

    assert client.post(f"/api/approvals/{approval_id}/approve", headers=other).status_code == 404
    assert client.post(f"/api/approvals/{approval_id}/reject", headers=other).status_code == 404
    assert client.post("/api/approvals/does-not-exist/approve", headers=owner).status_code == 404
    assert client.post("/api/approvals/does-not-exist/reject", headers=owner).status_code == 404


def test_memory_proposal_approval_indexes_once_and_replay_is_idempotent(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    approval_id = insert_approval(
        client,
        headers,
        "memory.propose",
        {"content": "오전 집중 시간을 선호함", "source": "AI 제안"},
        approval_id="memory-once",
    )
    indexed: list[tuple[str, str]] = []
    monkeypatch.setattr(calendar_routes, "index_memory", lambda memory_id, owner_id: indexed.append((memory_id, owner_id)))

    approved = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "approved"
    assert body["idempotent_replay"] is False
    memories = client.get("/api/memories", headers=headers).json()
    assert len(memories) == 1
    assert memories[0]["id"] == body["result"]["memory_id"]
    assert memories[0]["content"] == "오전 집중 시간을 선호함"
    assert indexed == [(memories[0]["id"], user_id(client, headers))]

    replay = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json() == {
        "id": approval_id,
        "status": "approved",
        "result": body["result"],
        "idempotent_replay": True,
    }
    assert indexed == [(memories[0]["id"], user_id(client, headers))]
    assert len(client.get("/api/memories", headers=headers).json()) == 1


def test_image_approval_runs_once_and_other_final_states_conflict(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    approval_id = insert_approval(
        client,
        headers,
        "image.generate",
        {"prompt": "작은 파란 새", "size": "1024x1024", "model": "fixture-model"},
        approval_id="image-once",
    )
    calls: list[str] = []

    def fake_generate(payload, user):
        calls.append(payload.prompt)
        return {"id": "generated-once", "url": "/api/images/generated-once"}

    monkeypatch.setattr(system_routes, "generate_image", fake_generate)
    approved = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["idempotent_replay"] is False
    assert calls == ["작은 파란 새"]

    replay = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert calls == ["작은 파란 새"]
    assert client.post(f"/api/approvals/{approval_id}/reject", headers=headers).status_code == 409


def test_rejection_is_idempotent_and_approved_or_rejected_states_conflict(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    rejected_id = insert_approval(
        client, headers, "calendar.create", {"title": "거절할 일정"}, approval_id="rejected-calendar"
    )

    rejected = client.post(f"/api/approvals/{rejected_id}/reject", headers=headers)
    assert rejected.status_code == 200
    assert rejected.json() == {"id": rejected_id, "status": "rejected", "idempotent_replay": False}
    replay = client.post(f"/api/approvals/{rejected_id}/reject", headers=headers)
    assert replay.status_code == 200
    assert replay.json() == {"id": rejected_id, "status": "rejected", "idempotent_replay": True}
    assert client.post(f"/api/approvals/{rejected_id}/approve", headers=headers).status_code == 409

    approved_id = insert_approval(
        client,
        headers,
        "memory.propose",
        {"content": "이미 처리된 요청"},
        approval_id="approved-memory",
        status="approved",
    )
    assert client.post(f"/api/approvals/{approved_id}/reject", headers=headers).status_code == 409


def test_google_calendar_conflict_recovers_by_getting_the_same_event_id(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    owner_id = user_id(client, headers)
    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (owner_id, "encrypted-test-fixture", "2035-01-01T00:00:00+00:00", api.iso_now()),
        )

    calls: list[tuple[str, str, dict | None]] = []

    def fake_google_request(request_user_id, method, path, *, params=None, body=None):
        assert request_user_id == owner_id
        calls.append((method, path, body))
        if method == "POST":
            return httpx.Response(409, json={"error": "duplicate event id"})
        assert method == "GET"
        return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]})

    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake_google_request)
    proposal = client.post(
        "/api/calendar/proposals",
        headers=headers,
        json={
            "provider": "google-calendar",
            "title": "테스트 일정",
            "starts_at": "2035-01-02T10:00:00+09:00",
            "ends_at": "2035-01-02T11:00:00+09:00",
            "notes": "테스트",
            "idempotency_key": "google-deduplicate-1",
        },
    )
    assert proposal.status_code == 200, proposal.text
    approval_id = proposal.json()["id"]
    assert calls == []

    approved = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    result = approved.json()["result"]
    assert result["verified"] is True
    assert result["event_id"] == calls[1][1].rsplit("/", 1)[-1]
    assert calls[0][0:2] == ("POST", "calendars/primary/events")
    assert calls[1][0] == "GET"
    assert calls[1][1] == f"calendars/primary/events/{calls[0][2]['id']}"
    assert len(calls) == 2

    replay = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert len(calls) == 2


def test_tool_approval_stays_pending_and_records_context_even_if_auto_approve_is_configured(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    owner_id = user_id(client, headers)
    monkeypatch.setenv("AUTO_APPROVE_TOOLS", "memory.propose")
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "45")
    context = ToolContext(
        user_id=owner_id,
        conversation_id="conversation-context",
        untrusted_seen=True,
        tool_call_id="call-context",
    )

    approval_id = _insert_approval(context, "memory.propose", {"content": "제안된 기억"})
    with api.get_db() as conn:
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    assert row["status"] == "pending"
    assert row["conversation_id"] == "conversation-context"
    assert row["tool_call_id"] == "call-context"
    assert row["influenced_by_untrusted"] == 1
    assert row["expires_at"]
    assert client.get("/api/memories", headers=headers).json() == []
    listed = next(item for item in client.get("/api/approvals", headers=headers).json() if item["id"] == approval_id)
    assert listed["influenced_by_untrusted"] is True
    assert listed["tool_call_id"] == "call-context"
    assert listed["conversation_id"] == "conversation-context"


def test_approval_expiration_is_lazily_applied_and_legacy_null_deadlines_remain_pending(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    fixed_now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(approval_service, "_now", lambda: fixed_now)
    expired_id = insert_approval(
        client,
        headers,
        "memory.propose",
        {"content": "만료될 기억"},
        approval_id="expired-on-list",
        expires_at="2026-12-07T23:59:59Z",
        tool_call_id="call-expired-list",
    )
    legacy_id = insert_approval(
        client,
        headers,
        "memory.propose",
        {"content": "기존 승인"},
        approval_id="legacy-null-expiry",
        expires_at=None,
    )

    listed = client.get("/api/approvals", headers=headers)
    assert listed.status_code == 200
    states = {item["id"]: item["status"] for item in listed.json()}
    assert states[expired_id] == "expired"
    assert states[legacy_id] == "pending"
    expired_audit = [item for item in client.get("/api/audit", headers=headers).json() if item["action"] == "approval.expired"]
    assert len(expired_audit) == 1
    assert expired_audit[0]["details"]["tool_call_id"] == "call-expired-list"

    response = client.post(f"/api/approvals/{expired_id}/approve", headers=headers)
    assert response.status_code == 410
    assert response.json()["detail"] == "승인 요청이 만료되었습니다. 새 요청을 만들어 주세요."
    assert len([item for item in client.get("/api/audit", headers=headers).json() if item["action"] == "approval.expired"]) == 1


def test_approval_attempt_lazily_expires_pending_request_and_returns_410(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    fixed_now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(approval_service, "_now", lambda: fixed_now)
    approval_id = insert_approval(
        client,
        headers,
        "calendar.create",
        {"title": "만료된 일정"},
        approval_id="expired-on-approve",
        expires_at="2026-12-07T23:59:59Z",
        tool_call_id="call-expired-approve",
    )

    response = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert response.status_code == 410
    with api.get_db() as conn:
        row = conn.execute("SELECT status FROM approvals WHERE id=?", (approval_id,)).fetchone()
    assert row["status"] == "expired"
    expired_audit = [item for item in client.get("/api/audit", headers=headers).json() if item["action"] == "approval.expired"]
    assert len(expired_audit) == 1
    assert expired_audit[0]["details"]["tool_call_id"] == "call-expired-approve"


def test_approval_policy_is_strict_and_auto_approve_setting_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(config, "_approval_policy_warning_emitted", False)
    monkeypatch.setattr(config, "_auto_approve_warning_emitted", False)
    monkeypatch.setenv("APPROVAL_POLICY", "default")
    monkeypatch.setenv("AUTO_APPROVE_TOOLS", "calendar.create")

    with caplog.at_level("WARNING", logger="morrow.approvals"):
        assert config.approval_policy() == "strict"
        assert config.approval_policy() == "strict"

    messages = [record.getMessage() for record in caplog.records]
    assert sum("Unsupported APPROVAL_POLICY" in message for message in messages) == 1
    assert sum("AUTO_APPROVE_TOOLS is unsupported" in message for message in messages) == 1


def test_approval_ttl_zero_disables_expiry_and_values_are_bounded(monkeypatch):
    fixed_now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "0")
    assert approval_service.approval_expiration(fixed_now) is None

    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "10081")
    assert config.approval_ttl_minutes() == 10080
    monkeypatch.setenv("APPROVAL_TTL_MINUTES", "not-a-number")
    assert config.approval_ttl_minutes() == 1440


def test_handler_registry_supports_registered_future_kind_and_rejects_unknown_kind():
    registry = approval_service.ApprovalHandlerRegistry()
    handler = lambda conn, row, user: approval_service.ApprovalExecution(response={"ok": True})
    registry.register("future.approval", handler)
    assert registry.get("future.approval") is handler
    with pytest.raises(api.HTTPException) as exc:
        registry.get("unknown.approval")
    assert exc.value.status_code == 400


def test_migration_0007_preserves_legacy_approvals_and_is_idempotent(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy-approvals.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    migrations = config.APP_DIR / "app" / "migrations"
    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript((migrations / "0001_initial_schema.sql").read_text(encoding="utf-8"))
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations VALUES(1, ?, ?)", ("0001_initial_schema.sql", "2026-01-01"))
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("legacy-user", "legacy@example.com", "fixture-hash", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("legacy-approval", "legacy-user", "calendar.create", '{"title":"old"}', "pending", "legacy-key", "2026-01-01", "2026-01-01"),
        )

    api.init_db()
    api.init_db()

    with sqlite3.connect(database_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM approvals WHERE id='legacy-approval'").fetchone()
        assert row["status"] == "pending"
        assert row["expires_at"] is None
        assert row["tool_call_id"] is None
        assert row["conversation_id"] is None
        assert row["influenced_by_untrusted"] == 0
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=7").fetchone()[0] == 1
        columns = {item["name"] for item in conn.execute("PRAGMA table_info(approvals)")}
        assert {"tool_call_id", "conversation_id", "expires_at", "influenced_by_untrusted"} <= columns
        indexes = {item["name"] for item in conn.execute("PRAGMA index_list(approvals)")}
        assert "idx_approvals_user_status_expiry" in indexes
