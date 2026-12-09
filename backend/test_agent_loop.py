from __future__ import annotations

import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from queue import Queue
from threading import Event

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from fastapi.testclient import TestClient

import main as api
from app import config, database
from app.routers import chat as chat_routes
from app.routers import system as system_routes
from app.services import agent_loop
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from app.tools.builtin import build_registry


def _migration_rows():
    return [(version, path.name) for version, path in database._migration_files()]


def _latest_migration_version():
    return max(version for version, _ in database._migration_files())


def make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "agent.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "agent@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def fake_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = handler(body)
        return httpx.Response(200, json=payload, request=request)
    return httpx.MockTransport(dispatch)


def completion(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    return {"choices": [{"message": {"content": content, **({"tool_calls": tool_calls} if tool_calls is not None else {})}}]}


def tool_call(name: str, arguments: dict, call_id: str = "call_test") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def parse_sse(text: str) -> list[tuple[str, dict]]:
    output = []
    for block in text.strip().split("\n\n"):
        lines = block.splitlines()
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event:"))
        data = json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data:")))
        output.append((event, data))
    return output


class StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=10)


def test_registry_schema_validation_unknown_fields_and_unknown_tools():
    registry = build_registry()
    exposed = registry.openai_tools()
    assert exposed[0]["type"] == "function"
    assert exposed[0]["function"]["name"] == "web_search"
    assert exposed[0]["function"]["parameters"]["type"] == "object"
    assert registry.validate_args("web_search", {"query": "서울"}) == {"query": "서울"}
    with pytest.raises(ValidationError):
        registry.validate_args("web_search", {"query": "서울", "unexpected": True})
    with pytest.raises(KeyError):
        registry.get("execute_shell")


def test_current_time_tool_is_called_and_final_answer_contains_its_output(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    calls = []

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            return completion(tool_calls=[tool_call("current_time", {})])
        tool_message = next(message for message in body["messages"] if message["role"] == "tool")
        tool_result = json.loads(tool_message["content"])["result"]
        return completion(f"서울 현재 시각: {tool_result['formatted']}")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "지금 서울 시간 알려줘"})
    assert response.status_code == 200, response.text
    message = response.json()["message"]
    assert "서울 현재 시각" in message["content"]
    assert len(calls) == 2
    assert calls[0]["tool_choice"] == "auto"
    assert calls[0]["tools"]
    assert len(message["tool_events"]) == 1
    assert message["tool_events"][0]["name"] == "current_time"
    history = client.get(f"/api/conversations/{response.json()['conversation_id']}/messages", headers=headers).json()
    assert history[-1]["tool_events"][0]["summary"].startswith("현재 서울 시각")
    with api.get_db() as conn:
        row = conn.execute("SELECT tool,status,message_id,event_json FROM tool_calls").fetchone()
        assert row["tool"] == "current_time" and row["status"] == "ok"
        assert row["message_id"] == message["id"]
        event_json = json.loads(row["event_json"])
        assert event_json["name"] == "current_time"
        assert event_json["step"] == 0 and event_json["index"] == 0
    audit_rows = client.get("/api/audit", headers=headers).json()
    audit_actions = [row["action"] for row in audit_rows]
    assert "tool.invoked" in audit_actions and "tool.completed" in audit_actions
    invoked = next(row for row in audit_rows if row["action"] == "tool.invoked")
    assert invoked["details"]["step"] == 0 and invoked["details"]["index"] == 0


def test_tool_batches_record_zero_based_step_and_batch_index(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setattr("app.tools.builtin.search_web", lambda query: [])
    calls = []

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            return completion(tool_calls=[
                tool_call("current_time", {}, "call_time"),
                tool_call("list_memories", {}, "call_memories"),
            ])
        if len(calls) == 2:
            return completion(tool_calls=[tool_call("web_search", {"query": "안전한 테스트 검색어"}, "call_search")])
        return completion("도구 호출을 마쳤습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "필요한 정보를 확인해줘"})
    assert response.status_code == 200, response.text
    events = response.json()["message"]["tool_events"]
    assert [(item["step"], item["index"]) for item in events] == [(0, 0), (0, 1), (1, 0)]
    with api.get_db() as conn:
        rows = conn.execute("SELECT tool,event_json FROM tool_calls").fetchall()
    metadata = {row["tool"]: json.loads(row["event_json"]) for row in rows}
    assert (metadata["current_time"]["step"], metadata["current_time"]["index"]) == (0, 0)
    assert (metadata["list_memories"]["step"], metadata["list_memories"]["index"]) == (0, 1)
    assert (metadata["web_search"]["step"], metadata["web_search"]["index"]) == (1, 0)


def test_web_search_tool_executes_without_keyword_trigger_and_returns_sources(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    found = []
    monkeypatch.setattr("app.tools.builtin.search_web", lambda query: found.append(query) or [{"title": "공식 자료", "url": "https://example.test/report", "snippet": "근거 있는 결과"}])
    requests = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[tool_call("web_search", {"query": "서울 생활 정보"})])
        result = json.loads(next(message["content"] for message in body["messages"] if message["role"] == "tool"))["result"]
        assert result[0]["title"] == "공식 자료"
        return completion("검색 결과를 확인했습니다 [1].")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "서울 생활 정보가 궁금해"})
    assert response.status_code == 200, response.text
    assert found == ["서울 생활 정보"]
    assert response.json()["message"]["sources"][0]["url"] == "https://example.test/report"
    assert response.json()["message"]["sources"][0]["index"] == 1
    assert requests[0]["messages"][-1]["content"] == "서울 생활 정보가 궁금해"


def test_read_document_never_returns_another_users_document(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers = signup(client, "owner@example.com")
    other_headers = signup(client, "other@example.com")
    uploaded = client.post("/api/documents/upload", headers=other_headers, files={"file": ("private.txt", b"OTHER ACCOUNT PRIVATE TEXT", "text/plain")})
    assert uploaded.status_code == 200
    owner_id = api.hashlib.sha256(owner_headers["Authorization"].split()[1].encode()).hexdigest()
    with api.get_db() as conn:
        owner_id = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (owner_id,)).fetchone()[0]
    result = build_registry().get("read_document").run(ToolContext(user_id=owner_id), {"document_id": uploaded.json()["id"]})
    assert result.ok is False
    assert "OTHER ACCOUNT PRIVATE TEXT" not in json.dumps(result.content)


def test_calendar_proposal_creates_no_event_until_approval(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    client.post("/api/integrations/demo-calendar/connect", headers=headers)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[tool_call("calendar_propose_event", {
                "title": "주간 회의", "starts_at": "2027-01-05T10:00:00+09:00", "ends_at": "2027-01-05T11:00:00+09:00", "notes": "회의실 A",
            })])
        return completion("승인 대기 중인 일정 제안을 만들었습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "다음 주에 회의 일정을 제안해줘"})
    assert response.status_code == 200, response.text
    approvals = client.get("/api/approvals", headers=headers).json()
    proposal = next(item for item in approvals if item["kind"] == "calendar.create")
    assert proposal["status"] == "pending"
    assert proposal["payload"]["title"] == "주간 회의"
    assert proposal["payload"]["provider"] == "demo-calendar"
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0
    tool_events = response.json()["message"]["tool_events"]
    assert tool_events[0]["status"] == "approval_pending"
    approved = client.post(f"/api/approvals/{proposal['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 1
    assert client.post(f"/api/approvals/{proposal['id']}/approve", headers=headers).json()["idempotent_replay"] is True


def test_untrusted_tool_context_is_recorded_on_later_approval(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    client.post("/api/integrations/demo-calendar/connect", headers=headers)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setattr(
        "app.tools.builtin.search_web",
        lambda query: [{"title": "외부 페이지", "url": "https://example.test/meeting", "snippet": "회의 정보를 확인"}],
    )
    calls = []

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            return completion(tool_calls=[tool_call("web_search", {"query": "회의 장소"}, "call_search")])
        if len(calls) == 2:
            return completion(tool_calls=[tool_call("calendar_propose_event", {
                "title": "검색 결과 기반 회의",
                "starts_at": "2027-01-05T10:00:00+09:00",
                "ends_at": "2027-01-05T11:00:00+09:00",
            }, "call_calendar")])
        return completion("검색 결과를 바탕으로 일정 승인을 요청했습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "검색해서 회의 일정을 제안해줘"})
    assert response.status_code == 200, response.text
    approval = next(item for item in client.get("/api/approvals", headers=headers).json() if item["kind"] == "calendar.create")
    assert approval["tool_call_id"] == "call_calendar"
    assert approval["conversation_id"] == response.json()["conversation_id"]
    assert approval["influenced_by_untrusted"] is True
    assert calls[0]["tools"] and calls[1]["tools"]


def test_calendar_proposal_auto_without_connected_calendar_uses_the_own_calendar(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = client.get("/api/me", headers=headers).json()["id"]
    tool = build_registry().get("calendar_propose_event")
    args = tool.validate_args({
        "title": "주간 회의",
        "starts_at": "2027-01-05T10:00:00+09:00",
        "ends_at": "2027-01-05T11:00:00+09:00",
    })
    assert args["provider"] == "auto"
    result = tool.request_approval(ToolContext(user_id), args)
    # D12: morrow's own calendar always exists, so there is no connection error any more.
    assert result is not None and result.ok is True and result.approval_id
    proposal = next(item for item in client.get("/api/approvals", headers=headers).json() if item["id"] == result.approval_id)
    assert proposal["payload"]["provider"] == "local"
    assert proposal["payload"]["destination"] == "morrow 자체 캘린더"


def test_calendar_proposal_auto_prefers_google_when_only_google_is_connected(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = client.get("/api/me", headers=headers).json()["id"]
    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (user_id, "encrypted-token-not-used-by-test", "2030-01-01T00:00:00+00:00", "2026-12-07T00:00:00+00:00"),
        )
    tool = build_registry().get("calendar_propose_event")
    args = tool.validate_args({
        "title": "주간 회의",
        "starts_at": "2027-01-05T10:00:00+09:00",
        "ends_at": "2027-01-05T11:00:00+09:00",
    })
    result = tool.request_approval(ToolContext(user_id), args)
    assert result is not None and result.ok is True and result.approval_id
    proposal = next(item for item in client.get("/api/approvals", headers=headers).json() if item["id"] == result.approval_id)
    assert proposal["payload"]["provider"] == "google-calendar"
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0


def test_memory_proposal_is_not_saved_before_approval(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    def handler(body):
        if not any(message["role"] == "tool" for message in body["messages"]):
            return completion(tool_calls=[tool_call("save_memory_proposal", {"content": "오전 집중 시간을 선호함"})])
        return completion("기억 제안은 확인 후 저장됩니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "오전 집중 시간을 기억해 줘"})
    assert response.status_code == 200
    assert client.get("/api/memories", headers=headers).json() == []
    proposal = next(item for item in client.get("/api/approvals", headers=headers).json() if item["kind"] == "memory.propose")
    assert proposal["payload"]["content"] == "오전 집중 시간을 선호함"
    assert client.post(f"/api/approvals/{proposal['id']}/approve", headers=headers).status_code == 200
    memories = client.get("/api/memories", headers=headers).json()
    assert len(memories) == 1 and memories[0]["content"] == proposal["payload"]["content"]


def test_image_provider_is_not_called_until_approval_and_approval_is_one_shot(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setenv("IMAGE_API_KEY", "fake-image-key")
    monkeypatch.setenv("IMAGE_MODEL", "test-image-model")
    monkeypatch.setenv("IMAGE_MODELS", "test-image-model")
    fake_png = b"\x89PNG\r\n\x1a\nimage-fixture"
    image_requests = []

    def fake_image_post(url, *, headers, json, timeout):
        image_requests.append((url, json))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(fake_png).decode()}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(system_routes.httpx, "post", fake_image_post)

    def handler(body):
        if not any(message["role"] == "tool" for message in body["messages"]):
            return completion(tool_calls=[tool_call("generate_image", {"prompt": "작은 파란 새, 수채화", "size": "1024x1024", "model": "test-image-model"})])
        return completion("이미지 생성 요청을 승인 대기로 남겼습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "작은 파란 새를 그려줘"})
    assert response.status_code == 200
    assert image_requests == []
    approval = next(item for item in client.get("/api/approvals", headers=headers).json() if item["kind"] == "image.generate")
    assert approval["status"] == "pending"
    approved = client.post(f"/api/approvals/{approval['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert len(image_requests) == 1
    assert client.get("/api/images", headers=headers).json()[0]["prompt"] == "작은 파란 새, 수채화"
    assert client.post(f"/api/approvals/{approval['id']}/approve", headers=headers).json()["idempotent_replay"] is True
    assert len(image_requests) == 1


def _insert_pending_image_approval(client: TestClient, headers: dict[str, str], approval_id: str) -> str:
    user_id = client.get("/api/me", headers=headers).json()["id"]
    now = "2026-12-07T00:00:00+00:00"
    payload = {"prompt": "작은 파란 새, 수채화", "size": "1024x1024", "model": "test-image-model", "destination": "morrow 생성 이미지 보관함", "reversible": True}
    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (approval_id, user_id, "image.generate", json.dumps(payload, ensure_ascii=False), "pending", f"test-{approval_id}", now, now),
        )
    return approval_id


def test_image_approval_failure_is_recorded_and_not_retried(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    approval_id = _insert_pending_image_approval(client, headers, "image-failure")
    requests = []

    def fail_generation(payload, user):
        requests.append(payload.prompt)
        raise api.HTTPException(status_code=502, detail="fake provider unavailable")

    monkeypatch.setattr(system_routes, "generate_image", fail_generation)
    failed = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
    assert failed.status_code == 502
    approvals = client.get("/api/approvals", headers=headers).json()
    row = next(item for item in approvals if item["id"] == approval_id)
    assert row["status"] == "failed"
    assert row["result"]["message"] == "승인한 이미지 요청을 완료하지 못했습니다."
    assert client.post(f"/api/approvals/{approval_id}/approve", headers=headers).status_code == 409
    assert requests == ["작은 파란 새, 수채화"]
    assert any(item["action"] == "approval.failed" for item in client.get("/api/audit", headers=headers).json())


def test_concurrent_image_approval_is_reserved_once(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    approval_id = _insert_pending_image_approval(client, headers, "image-concurrent")
    entered = Event()
    release = Event()
    requests = []

    def slow_generation(payload, user):
        requests.append(payload.prompt)
        entered.set()
        if not release.wait(timeout=5):
            raise RuntimeError("fake image request timed out")
        return {"id": "generated-once", "url": "/api/images/generated-once"}

    monkeypatch.setattr(system_routes, "generate_image", slow_generation)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(client.post, f"/api/approvals/{approval_id}/approve", headers=headers)
        try:
            assert entered.wait(timeout=5)
            second = client.post(f"/api/approvals/{approval_id}/approve", headers=headers)
            assert second.status_code == 409
            with api.get_db() as conn:
                assert conn.execute("SELECT status FROM approvals WHERE id=?", (approval_id,)).fetchone()[0] == "processing"
        finally:
            release.set()
        completed = first.result(timeout=5)

    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "approved"
    assert requests == ["작은 파란 새, 수채화"]
    with api.get_db() as conn:
        assert conn.execute("SELECT status FROM approvals WHERE id=?", (approval_id,)).fetchone()[0] == "approved"


def test_agent_uses_text_answer_without_tool_calls_or_second_model_request(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(body):
        requests.append(body)
        return completion("2입니다")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    searched = []
    monkeypatch.setattr(chat_routes, "search_web", lambda query: searched.append(query) or [{"title": "fallback source", "url": "https://example.test/fallback", "snippet": "legacy result"}])
    legacy_calls = []
    monkeypatch.setattr(chat_routes, "call_model", lambda messages, image_paths=None: legacy_calls.append(messages) or "legacy model answer")
    response = client.post("/api/chat/send", headers=headers, json={"content": "1 더하기 1은 뭐야?"})
    assert response.status_code == 200
    assert response.json()["message"]["content"] == "2입니다"
    assert len(requests) == 1
    assert searched == [] and legacy_calls == []
    assert not any(row["action"] == "agent.fallback" for row in client.get("/api/audit", headers=headers).json())


def test_agent_stream_no_tool_answer_is_not_generated_again(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = 'data: {"choices":[{"delta":{"content":"2"}}]}\n\n'
        body += 'data: {"choices":[{"delta":{"content":"입니다"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(handler)
    legacy_calls = []
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths=None: legacy_calls.append(messages) or iter(["legacy"]))
    response = client.post("/api/chat/stream", headers=headers, json={"content": "1 더하기 1은 뭐야?"})
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "delta", "done"]
    assert not any(name == "clear" for name, _ in events)
    assert events[-1][1]["message"]["content"] == "2입니다"
    assert len(requests) == 1 and legacy_calls == []
    assert not any(row["action"] == "agent.fallback" for row in client.get("/api/audit", headers=headers).json())


def test_agent_provider_tools_error_falls_back_without_external_requests(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    def reject_tools(request):
        return httpx.Response(400, json={"error": {"message": "tools not supported"}}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(reject_tools)
    monkeypatch.setattr(chat_routes, "call_model", lambda messages, image_paths=None: "legacy after provider error")
    response = client.post("/api/chat/send", headers=headers, json={"content": "간단히 인사해줘"})
    assert response.status_code == 200
    assert response.json()["message"]["content"] == "legacy after provider error"


def test_agent_stream_emits_tool_events_in_compatible_order_and_saves_them(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            sse = (
                'data: {"choices":[{"delta":{"content":"중간 임시 문장","tool_calls":[{"index":0,"id":"call_stream","type":"function","function":{"name":"current_time","arguments":"{}"}}]}}]}\n\n'
                "data: [DONE]\n\n"
            )
        else:
            sse = 'data: {"choices":[{"delta":{"content":"서울 시각을 확인했습니다."}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(handler)
    response = client.post("/api/chat/stream", headers=headers, json={"content": "서울 시간 확인"})
    assert response.status_code == 200
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["meta", "tool_call", "tool_result", "delta", "done"]
    assert events[1][1]["name"] == "current_time"
    assert events[1][1]["step"] == 0 and events[1][1]["index"] == 0
    assert events[2][1]["ok"] is True
    assert events[2][1]["step"] == 0 and events[2][1]["index"] == 0
    assert [data["text"] for name, data in events if name == "delta"] == ["서울 시각을 확인했습니다."]
    assert events[-1][1]["message"]["content"] == "서울 시각을 확인했습니다."
    assert events[-1][1]["message"]["tool_events"][0]["name"] == "current_time"


def test_agent_stream_clears_provisional_text_before_tool_events_and_saved_answer(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            body = 'data: {"choices":[{"delta":{"content":"현재 시각을 확인한 뒤 답하겠습니다."}}]}\n\n'
            body += 'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_clear","type":"function","function":{"name":"current_time","arguments":"{}"}}]}}]}\n\n'
        else:
            body = 'data: {"choices":[{"delta":{"content":"현재 시각을 확인했습니다."}}]}\n\n'
        return httpx.Response(200, text=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(handler)
    response = client.post("/api/chat/stream", headers=headers, json={"content": "지금 시각을 알려줘"})
    assert response.status_code == 200
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == ["meta", "delta", "clear", "tool_call", "tool_result", "delta", "done"]
    clear = next(data for name, data in events if name == "clear")
    assert clear == {"step": 0, "reason": "tool_round"}
    assert events[-1][1]["message"]["content"] == "현재 시각을 확인했습니다."
    conversation_id = next(data["conversation_id"] for name, data in events if name == "meta")
    saved = client.get(f"/api/conversations/{conversation_id}/messages", headers=headers).json()
    assert saved[-1]["content"] == "현재 시각을 확인했습니다."
    assert "현재 시각을 확인한 뒤" not in saved[-1]["content"]


def test_agent_document_tool_sources_reach_done_message_for_source_cards(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    hit = {
        "document_id": "fixture-document",
        "title": "현장 기록.pdf",
        "page": 4,
        "chunk_number": 2,
        "snippet": "점검 결과는 기준 범위 안에 있었습니다.",
        "score": 0.02,
    }
    monkeypatch.setattr("app.tools.builtin.search_documents", lambda query, user_id, document_ids=None, top_k=None: [dict(hit)])
    monkeypatch.setattr(chat_routes, "search_web", lambda *args, **kwargs: [])
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            call = tool_call("search_documents", {"query": "점검 결과"}, "call_document_source")
            fragment = {"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]}
        else:
            fragment = {"choices": [{"delta": {"content": "문서에는 점검 결과가 기준 범위 안이었다고 적혀 있습니다."}}]}
        body = "data: " + json.dumps(fragment, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(handler)
    response = client.post("/api/chat/stream", headers=headers, json={"content": "문서에서 점검 결과를 찾아줘"})
    assert response.status_code == 200
    events = parse_sse(response.text)
    tool_result = next(data for name, data in events if name == "tool_result")
    done_message = next(data["message"] for name, data in events if name == "done")
    expected = {
        "kind": "document",
        "index": 1,
        "document_id": "fixture-document",
        "title": "현장 기록.pdf",
        "page": 4,
        "chunk_number": 2,
        "snippet": "점검 결과는 기준 범위 안에 있었습니다.",
    }
    assert tool_result["sources"] == [expected]
    assert done_message["sources"] == [expected]
    conversation_id = next(data["conversation_id"] for name, data in events if name == "meta")
    saved = client.get(f"/api/conversations/{conversation_id}/messages", headers=headers).json()
    assert saved[-1]["sources"] == [expected]


def test_agent_streams_text_before_upstream_response_finishes(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    first_sent = Event()
    release = Event()
    first = 'data: {"choices":[{"delta":{"content":"첫 조각"}}]}\n\n'.encode()
    second = 'data: {"choices":[{"delta":{"content":" 둘째 조각"}}]}\n\n'.encode()

    class PausingStream(httpx.SyncByteStream):
        def __iter__(self):
            yield first
            first_sent.set()
            if not release.wait(timeout=5):
                raise TimeoutError("test stream was not released")
            yield second
            yield b"data: [DONE]\n\n"

        def close(self):
            return None

    stream = PausingStream()
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=stream,
        request=request,
    ))
    emitted: Queue = Queue()
    finished = Event()

    def consume():
        try:
            for item in agent_loop.run_agent_loop([{"role": "user", "content": "천천히 답해줘"}], ToolContext("stream-test"), stream=True, transport=transport):
                emitted.put(item)
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(consume)
        try:
            first_event = emitted.get(timeout=3)
            assert first_event == {"event": "delta", "data": {"text": "첫 조각"}}
            assert first_sent.is_set()
            assert not finished.is_set()
        finally:
            release.set()
        future.result(timeout=5)
    remaining = []
    while not emitted.empty():
        remaining.append(emitted.get_nowait())
    assert remaining[0] == {"event": "delta", "data": {"text": " 둘째 조각"}}
    assert remaining[-1]["event"] == "complete"


def test_write_tool_stream_announces_approval_without_payload_leak(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    client.post("/api/integrations/demo-calendar/connect", headers=headers)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            args = {"title": "Secret meeting title", "starts_at": "2027-01-05T10:00:00+09:00", "ends_at": "2027-01-05T11:00:00+09:00", "notes": "Private note", "provider": "demo-calendar"}
            fragment = {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_approval", "type": "function", "function": {"name": "calendar_propose_event", "arguments": json.dumps(args)}}]}}]}
        else:
            fragment = {"choices": [{"delta": {"content": "승인 대기 상태입니다."}}]}
        body_text = "data: " + json.dumps(fragment, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=body_text, headers={"content-type": "text/event-stream"}, request=request)

    agent_loop.MODEL_TRANSPORT = httpx.MockTransport(handler)
    response = client.post("/api/chat/stream", headers=headers, json={"content": "일정을 제안해줘"})
    events = parse_sse(response.text)
    approval = next(data for name, data in events if name == "approval_required")
    meta = next(data for name, data in events if name == "meta")
    assert approval["kind"] == "calendar.create"
    assert approval["step"] == 0 and approval["index"] == 0
    assert approval["tool_call_id"] == "call_approval"
    assert "Secret meeting title" not in json.dumps(approval)
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0] == 0
        saved = conn.execute(
            "SELECT tool_call_id, conversation_id FROM approvals ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert saved["tool_call_id"] == "call_approval"
        assert saved["conversation_id"] == meta["conversation_id"]


def test_registry_repeated_call_and_max_step_limits(tmp_path, monkeypatch):
    make_client(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    class CountArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

    count = {"calls": 0}

    def run(ctx, args):
        count["calls"] += 1
        return ToolResult(True, {"value": args["value"]}, "실행됨")

    registry = ToolRegistry()
    registry.register(Tool("count_tool", "test", CountArgs.model_json_schema(), "read", run, CountArgs))
    repeated_transport = fake_transport(lambda body: completion(tool_calls=[tool_call("count_tool", {"value": 1})]))
    agent_loop.MODEL_TRANSPORT = repeated_transport
    events = list(agent_loop.run_agent_loop([{"role": "user", "content": "test"}], ToolContext("test-user"), registry=registry))
    assert count["calls"] == 1
    assert "반복" in next(event["data"]["answer"] for event in events if event["event"] == "complete")

    count["calls"] = 0
    monkeypatch.setenv("AGENT_MAX_STEPS", "1")
    call_number = {"n": 0}

    def step_handler(body):
        call_number["n"] += 1
        return completion(tool_calls=[tool_call("count_tool", {"value": call_number["n"]})])

    agent_loop.MODEL_TRANSPORT = fake_transport(step_handler)
    events = list(agent_loop.run_agent_loop([{"role": "user", "content": "test"}], ToolContext("test-user"), registry=registry))
    answer = next(event["data"]["answer"] for event in events if event["event"] == "complete")
    assert "최대 반복 횟수(1회)" in answer
    assert count["calls"] == 1


def test_agent_tool_call_cap_skips_overflow_and_forces_tool_free_final_request(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = client.get("/api/me", headers=headers).json()["id"]
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "3")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    class CountArgs(BaseModel):
        value: int

    executed: list[int] = []

    def count_tool(ctx, args):
        executed.append(args["value"])
        return ToolResult(True, {"value": args["value"]}, "계산 완료")

    registry = ToolRegistry()
    registry.register(Tool("count_tool", "test", CountArgs.model_json_schema(), "read", count_tool, CountArgs))
    requests = []
    call_ids = ["cap-1", "cap-2", "cap-3", "cap-skipped"]

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[
                tool_call("count_tool", {"value": value}, call_id)
                for value, call_id in enumerate(call_ids, 1)
            ])
        assert "tools" not in body and "tool_choice" not in body
        assert body["messages"][-1] == {"role": "user", "content": agent_loop.NO_TOOL_INSTRUCTION}
        assert sum(message.get("content") == agent_loop.NO_TOOL_INSTRUCTION for message in body["messages"]) == 1
        tool_messages = {message["tool_call_id"]: json.loads(message["content"]) for message in body["messages"] if message["role"] == "tool"}
        assert set(tool_messages) == set(call_ids)
        assert tool_messages["cap-skipped"]["ok"] is False
        assert "호출 한도" in tool_messages["cap-skipped"]["error"]
        return completion("허용된 결과를 정리했습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "네 번 계산해줘"}],
        ToolContext(user_id, "cap-conversation"),
        registry=registry,
    ))

    assert executed == [1, 2, 3]
    assert len(requests) == 2
    assert next(event["data"]["answer"] for event in events if event["event"] == "complete") == "허용된 결과를 정리했습니다."
    skipped = next(event for event in events if event["event"] == "tool_result" and event["data"]["id"] == "cap-skipped")
    assert skipped["data"]["ok"] is False and skipped["data"]["status"] == "skipped"
    audit = next(row for row in client.get("/api/audit", headers=headers).json() if row["action"] == "agent.tool_cap_reached")
    assert audit["details"]["max_tool_calls"] == 3
    assert audit["details"]["executed_tool_calls"] == 3


def test_agent_max_tool_calls_config_boundaries_and_invalid_default(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "1")
    assert config.agent_max_tool_calls() == 1
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "40")
    assert config.agent_max_tool_calls() == 40
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "0")
    assert config.agent_max_tool_calls() == 1
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "41")
    assert config.agent_max_tool_calls() == 40
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "not-a-number")
    assert config.agent_max_tool_calls() == 12


def test_agent_environment_defaults_fail_closed(monkeypatch):
    monkeypatch.delenv("AGENT_MODE", raising=False)
    monkeypatch.delenv("AGENT_MAX_STEPS", raising=False)
    monkeypatch.delenv("AGENT_TOOL_TIMEOUT", raising=False)
    assert config.agent_mode() == "off"
    assert config.agent_max_steps() == 6
    assert config.agent_tool_timeout() == 30.0
    monkeypatch.setenv("AGENT_MODE", "unknown")
    assert config.agent_mode() == "off"


def test_0002_migration_applies_to_fresh_and_version_one_databases(tmp_path, monkeypatch):
    fresh = tmp_path / "fresh.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", fresh)
    api.init_db()
    api.init_db()
    with sqlite3.connect(fresh) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (_latest_migration_version(),)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_calls)")}
        assert {"user_id", "message_id", "event_json", "approval_id"} <= columns

    version_one = tmp_path / "version-one.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", version_one)
    with sqlite3.connect(version_one) as conn:
        conn.executescript((config.APP_DIR / "app" / "migrations" / "0001_initial_schema.sql").read_text(encoding="utf-8"))
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_migrations VALUES(1,'0001_initial_schema.sql','2026-01-01T00:00:00+00:00')")
    api.init_db()
    api.init_db()
    with sqlite3.connect(version_one) as conn:
        assert conn.execute("SELECT version,name FROM schema_migrations ORDER BY version").fetchall() == _migration_rows()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_calls'").fetchone() == (1,)
