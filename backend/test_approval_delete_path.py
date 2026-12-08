from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import agent_loop


BACKEND_ROOT = Path(__file__).resolve().parent
SMOKE_SCRIPT = BACKEND_ROOT / "scripts" / "smoke_approval_delete.py"


def make_client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "approval-delete.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-placeholder")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "")
    api.init_db()
    return TestClient(api.app)


def signup(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def fake_calendar_model(call_id: str, title: str) -> httpx.MockTransport:
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        has_tool_result = any(message.get("role") == "tool" for message in body.get("messages", []))
        if has_tool_result:
            message = {"content": "합성 테스트 턴이 끝났습니다."}
        else:
            message = {
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "calendar_propose_event",
                            "arguments": json.dumps(
                                {
                                    "title": title,
                                    "starts_at": "2030-01-05T10:00:00+09:00",
                                    "ends_at": "2030-01-05T11:00:00+09:00",
                                    "notes": "합성 테스트 데이터",
                                    "provider": "demo-calendar",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
        return httpx.Response(200, json={"choices": [{"message": message}]}, request=request)

    return httpx.MockTransport(dispatch)


def create_calendar_approval(
    client: TestClient,
    headers: dict[str, str],
    monkeypatch,
    call_id: str,
) -> tuple[str, dict]:
    monkeypatch.setattr(agent_loop, "MODEL_TRANSPORT", fake_calendar_model(call_id, f"합성 일정 {call_id}"))
    response = client.post(
        "/api/chat/send",
        headers=headers,
        json={"content": "격리 환경에서 데모 캘린더 승인 경로를 확인해 주세요."},
    )
    assert response.status_code == 200, response.text
    conversation_id = str(response.json()["conversation_id"])
    listed = client.get("/api/approvals", headers=headers)
    assert listed.status_code == 200, listed.text
    approval = next(
        item
        for item in listed.json()
        if item.get("conversation_id") == conversation_id and item.get("tool_call_id") == call_id
    )
    assert approval["kind"] == "calendar.create"
    assert approval["status"] == "pending"
    assert approval["payload"]["provider"] == "demo-calendar"
    return conversation_id, approval


def test_delete_conversation_preserves_only_executed_approval_and_isolates_users(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers = signup(client, "approval-owner@example.com")
    other_headers = signup(client, "approval-other@example.com")
    assert client.post("/api/integrations/demo-calendar/connect", headers=owner_headers).status_code == 200
    assert client.post("/api/integrations/demo-calendar/connect", headers=other_headers).status_code == 200

    pending_conversation, pending = create_calendar_approval(client, owner_headers, monkeypatch, "pending-call")
    approved_conversation, approved = create_calendar_approval(client, owner_headers, monkeypatch, "approved-call")
    rejected_conversation, rejected = create_calendar_approval(client, owner_headers, monkeypatch, "rejected-call")
    expired_conversation, expired = create_calendar_approval(client, owner_headers, monkeypatch, "expired-call")
    owner_other_conversation, owner_other = create_calendar_approval(
        client, owner_headers, monkeypatch, "owner-other-call"
    )
    other_conversation, other_user = create_calendar_approval(client, other_headers, monkeypatch, "other-user-call")

    approved_response = client.post(f"/api/approvals/{approved['id']}/approve", headers=owner_headers)
    assert approved_response.status_code == 200, approved_response.text
    assert approved_response.json()["status"] == "approved"
    rejected_response = client.post(f"/api/approvals/{rejected['id']}/reject", headers=owner_headers)
    assert rejected_response.status_code == 200, rejected_response.text
    assert rejected_response.json()["status"] == "rejected"

    expired_at = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )
    with api.get_db() as conn:
        conn.execute("UPDATE approvals SET expires_at=? WHERE id=?", (expired_at, expired["id"]))
    expired_list = client.get("/api/approvals", headers=owner_headers)
    assert expired_list.status_code == 200, expired_list.text
    assert next(item for item in expired_list.json() if item["id"] == expired["id"])["status"] == "expired"
    expired_attempt = client.post(f"/api/approvals/{expired['id']}/approve", headers=owner_headers)
    assert expired_attempt.status_code == 410

    other_user_delete = client.delete(f"/api/conversations/{other_conversation}", headers=owner_headers)
    assert other_user_delete.status_code == 404

    assert client.delete(f"/api/conversations/{pending_conversation}", headers=owner_headers).status_code == 200
    with api.get_db() as conn:
        deletes_before_retry = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action='conversation.deleted'"
        ).fetchone()[0]
    repeated_delete = client.delete(f"/api/conversations/{pending_conversation}", headers=owner_headers)
    assert repeated_delete.status_code == 404
    with api.get_db() as conn:
        deletes_after_retry = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action='conversation.deleted'"
        ).fetchone()[0]
    assert deletes_after_retry == deletes_before_retry

    for conversation_id in (approved_conversation, rejected_conversation, expired_conversation):
        deleted = client.delete(f"/api/conversations/{conversation_id}", headers=owner_headers)
        assert deleted.status_code == 200, deleted.text

    with api.get_db() as conn:
        approvals = {
            row["id"]: (row["status"], row["conversation_id"])
            for row in conn.execute("SELECT id,status,conversation_id FROM approvals")
        }
        assert pending["id"] not in approvals
        assert rejected["id"] not in approvals
        assert expired["id"] not in approvals
        assert approvals[approved["id"]] == ("approved", None)
        assert approvals[owner_other["id"]] == ("pending", owner_other_conversation)
        assert approvals[other_user["id"]] == ("pending", other_conversation)

        for conversation_id in (pending_conversation, approved_conversation, rejected_conversation, expired_conversation):
            assert conn.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE conversation_id=?", (conversation_id,)
            ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 1
        executed_audits = [
            json.loads(row["details_json"])
            for row in conn.execute("SELECT details_json FROM audit_log WHERE action='approval.executed'")
        ]
        assert sum(row.get("approval_id") == approved["id"] for row in executed_audits) == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE id=?", (other_conversation,)
        ).fetchone()[0] == 1


def test_smoke_script_dry_run_uses_temp_db_and_external_urls_are_rejected():
    dry_run = subprocess.run(
        [sys.executable, str(SMOKE_SCRIPT), "--dry-run"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert dry_run.returncode == 0, dry_run.stderr
    assert "격리된 임시 SQLite DB" in dry_run.stdout
    assert "외부 API 호출 | 없음" in dry_run.stdout

    rejected = subprocess.run(
        [
            sys.executable,
            str(SMOKE_SCRIPT),
            "--base-url",
            "https://example.invalid",
            "--allow-local-test-instance",
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert rejected.returncode != 0
    assert "로컬" in rejected.stderr or "허용" in rejected.stderr
    assert "example.invalid" not in rejected.stderr
