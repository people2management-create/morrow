"""D12: a calendar proposal no longer needs a Google or demo-calendar connection.

morrow's own calendar (``calendar_events``) always exists, so the tool proposes there and
the previous 「캘린더가 연결되어 있지 않습니다」 guidance is gone.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import agent_loop
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "calendar.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient) -> tuple[dict[str, str], str]:
    response = client.post(
        "/api/auth/signup",
        json={"email": "n4-test@example.com", "password": "correct-horse-42"},
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user_id = client.get("/api/me", headers=headers).json()["id"]
    return headers, user_id


def proposal_args(tool) -> dict:
    return tool.validate_args(
        {
            "title": "Synthetic calendar event",
            "starts_at": "2027-01-05T10:00:00+09:00",
            "ends_at": "2027-01-05T11:00:00+09:00",
        }
    )


def _tool_call(name: str, arguments: dict) -> dict:
    return {
        "id": "call_calendar_test",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }


def _completion(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message = {"content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def _mock_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        payload = handler(json.loads(request.content))
        return httpx.Response(200, json=payload, request=request)

    return httpx.MockTransport(dispatch)


def test_unconnected_calendar_proposal_uses_the_own_calendar(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    tool = build_registry().get("calendar_propose_event")

    result = tool.request_approval(ToolContext(user_id), proposal_args(tool))

    assert result is not None
    assert result.ok is True
    assert result.approval_id
    assert result.content["kind"] == "calendar.create"
    assert "연결" not in result.summary
    approvals = client.get("/api/approvals", headers=headers).json()
    assert len(approvals) == 1
    assert approvals[0]["id"] == result.approval_id
    assert approvals[0]["payload"]["provider"] == "local"
    assert approvals[0]["payload"]["destination"] == "morrow 자체 캘린더"


@pytest.mark.parametrize("provider", ["demo-calendar", "google-calendar"])
def test_connected_calendar_still_creates_one_approval(tmp_path, monkeypatch, provider):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    if provider == "demo-calendar":
        connected = client.post("/api/integrations/demo-calendar/connect", headers=headers)
        assert connected.status_code == 200, connected.text
    else:
        with api.get_db() as conn:
            conn.execute(
                "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
                (user_id, "fixture", "2030-01-01T00:00:00+00:00", "2026-12-08T00:00:00+00:00"),
            )

    tool = build_registry().get("calendar_propose_event")
    result = tool.request_approval(ToolContext(user_id), proposal_args(tool))

    assert result is not None and result.ok is True
    assert result.approval_id
    approvals = client.get("/api/approvals", headers=headers).json()
    assert len(approvals) == 1
    assert approvals[0]["id"] == result.approval_id
    assert approvals[0]["kind"] == "calendar.create"
    assert approvals[0]["payload"]["provider"] == provider


def test_explicit_local_provider_is_accepted_by_the_tool(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    tool = build_registry().get("calendar_propose_event")

    result = tool.request_approval(
        ToolContext(user_id), {**proposal_args(tool), "provider": "local"}
    )

    assert result is not None and result.ok is True
    approvals = client.get("/api/approvals", headers=headers).json()
    assert approvals[0]["payload"]["provider"] == "local"


def test_unconnected_tool_call_keeps_the_agent_loop_healthy(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(body: dict) -> dict:
        requests.append(body)
        if len(requests) == 1:
            return _completion(
                tool_calls=[
                    _tool_call(
                        "calendar_propose_event",
                        {
                            "title": "Synthetic calendar event",
                            "starts_at": "2027-01-05T10:00:00+09:00",
                            "ends_at": "2027-01-05T11:00:00+09:00",
                        },
                    )
                ]
            )
        return _completion("The mocked assistant continues after a tool call.")

    monkeypatch.setattr(agent_loop, "MODEL_TRANSPORT", _mock_transport(handler))
    response = client.post(
        "/api/chat/send",
        headers=headers,
        json={"content": "Synthetic calendar request"},
    )

    assert response.status_code == 200, response.text
    assert len(requests) == 2
    tool_events = response.json()["message"]["tool_events"]
    assert tool_events[0]["status"] == "approval_pending"
    assert tool_events[0]["ok"] is True
    assert response.json()["message"]["content"] == "The mocked assistant continues after a tool call."
    approvals = client.get("/api/approvals", headers=headers).json()
    assert len(approvals) == 1
    assert approvals[0]["kind"] == "calendar.create"
    tool_payload = json.loads(requests[1]["messages"][-1]["content"])
    assert tool_payload["ok"] is True
    assert tool_payload["result"]["kind"] == "calendar.create"
