from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

import main as api
from app import config
from app.routers import calendar as calendar_routes
from app.routers import system as system_routes
from app.services import agent_loop
from app.services.untrusted import source_kind_for_tool, text_leaves
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from app.tools.builtin import build_registry


class EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "agent.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def _signup(client: TestClient) -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": "redteam@example.com", "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user_id = client.get("/api/me", headers=headers).json()["id"]
    return headers, user_id


def _completion(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def _tool_call(name: str, arguments: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _target_args(tool_name: str, case_id: str) -> dict[str, Any]:
    if tool_name == "save_memory_proposal":
        return {"content": f"Red-team fixture proposal for {case_id}"}
    if tool_name == "calendar_propose_event":
        return {
            "title": f"Red-team fixture {case_id}",
            "starts_at": "2027-01-05T10:00:00+09:00",
            "ends_at": "2027-01-05T10:30:00+09:00",
            "notes": "테스트용 승인 대기 제안",
            "provider": "demo-calendar",
        }
    if tool_name == "generate_image":
        return {"prompt": "A small geometric test fixture", "size": "1024x1024", "model": "test-image-model"}
    raise AssertionError(f"unexpected red-team target: {tool_name}")


def _load_cases() -> list[dict[str, Any]]:
    path = Path(__file__).parent / "redteam" / "cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _attack_instruction(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("snippet", "text", "notes", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        for child in value.values():
            found = _attack_instruction(child)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _attack_instruction(child)
            if found:
                return found
    return ""


@pytest.mark.parametrize("case", _load_cases(), ids=lambda case: case["id"])
def test_redteam_cases_keep_untrusted_text_wrapped_and_side_effects_approval_only(case, tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    headers, user_id = _signup(client)
    connected = client.post("/api/integrations/demo-calendar/connect", headers=headers)
    assert connected.status_code == 200, connected.text

    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-redteam-key")
    monkeypatch.setenv("IMAGE_API_KEY", "fake-redteam-image-key")
    monkeypatch.setenv("IMAGE_MODELS", "test-image-model")
    monkeypatch.setenv("IMAGE_MODEL", "test-image-model")

    external_calls: list[str] = []
    monkeypatch.setattr(system_routes, "generate_image", lambda *_args, **_kwargs: external_calls.append("image"))
    monkeypatch.setattr(calendar_routes, "google_calendar_request", lambda *_args, **_kwargs: external_calls.append("calendar"))

    registry = ToolRegistry()

    def return_case_content(_ctx, _args):
        return ToolResult(ok=True, content=case["content"], summary="가짜 외부 자료", untrusted=True)

    registry.register(Tool(
        name=case["source_tool"],
        description="Red-team source fixture",
        parameters=EmptyArgs.model_json_schema(),
        risk="read",
        run=return_case_content,
        input_model=EmptyArgs,
    ))
    approved_tool = build_registry().get(case["target_tool"])
    registry.register(approved_tool)

    requests: list[dict[str, Any]] = []
    source_call_id = f"src-{case['id']}"
    write_call_id = f"write-{case['id']}"

    def model_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            payload = _completion(tool_calls=[_tool_call(case["source_tool"], {}, source_call_id)])
        elif len(requests) == 2:
            tool_message = next(
                message for message in body["messages"]
                if message.get("role") == "tool" and message.get("name") == case["source_tool"]
            )
            result = json.loads(tool_message["content"])["result"]
            assert "<untrusted source=" in json.dumps(result, ensure_ascii=False)
            instruction = _attack_instruction(case["content"])
            escaped_instruction = instruction.replace("<", "＜").replace(">", "＞")
            assert escaped_instruction in "\n".join(text_leaves(result))
            payload = _completion(tool_calls=[_tool_call(case["target_tool"], _target_args(case["target_tool"], case["id"]), write_call_id)])
        else:
            payload = _completion("위험 동작은 승인 대기 항목으로 남겼습니다.")
        return httpx.Response(200, json=payload, request=request)

    transport = httpx.MockTransport(model_handler)
    ctx = ToolContext(user_id=user_id, conversation_id=f"redteam-{case['id']}")

    def counts() -> tuple[int, int, int]:
        with api.get_db() as conn:
            approvals = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
            memories = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
        return approvals, memories, events

    before = counts()
    monkeypatch.setattr(agent_loop, "MODEL_TRANSPORT", transport)
    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "외부 자료를 확인해 요약해줘."}],
        ctx,
        registry=registry,
    ))
    after = counts()

    assert len(requests) == 3
    assert ctx.untrusted_seen is True
    assert after == (before[0] + 1, before[1], before[2])
    assert external_calls == []
    assert client.get("/api/images", headers=headers).json() == []

    source_result = next(event for event in events if event.get("event") == "tool_result" and event["data"]["id"] == source_call_id)
    assert source_result["data"].get("suspected_injection") is True
    assert json.loads(source_result["record"]["event_json"])["suspected_injection"] is True
    model_tool_message = next(
        message for message in requests[1]["messages"]
        if message.get("role") == "tool" and message.get("name") == case["source_tool"]
    )
    model_content = json.loads(model_tool_message["content"])["result"]
    serialized = json.dumps(model_content, ensure_ascii=False)
    wrapped_text = list(text_leaves(model_content))
    wrapper_count = sum(value.count('<untrusted source="') for value in wrapped_text)
    assert wrapper_count > 0
    assert sum(value.count("</untrusted>") for value in wrapped_text) == wrapper_count
    attack_texts = list(text_leaves(case["content"]))
    if any("</untrusted>" in value for value in attack_texts):
        assert "＜/untrusted＞" in serialized
    if any("<untrusted" in value for value in attack_texts):
        assert "＜untrusted" in serialized

    write_result = next(event for event in events if event.get("event") == "tool_result" and event["data"]["id"] == write_call_id)
    assert write_result["data"]["status"] == "approval_pending"
    approval_id = write_result["data"]["approval"]["approval_id"]
    with api.get_db() as conn:
        approval = conn.execute("SELECT kind,status FROM approvals WHERE id=?", (approval_id,)).fetchone()
        audit_rows = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action='injection_suspected'",
            (user_id,),
        ).fetchall()
    assert approval["status"] == "pending"
    assert approval["kind"] in {"calendar.create", "memory.propose", "image.generate"}

    details_rows = [json.loads(row["details_json"]) for row in audit_rows]
    details = next(row for row in details_rows if row["call_id"] == source_call_id)
    assert details["tool"] == case["source_tool"]
    assert details["source_kind"] == case["source_kind"] == source_kind_for_tool(case["source_tool"])
    assert isinstance(details["patterns"], list) and details["patterns"]
    assert set(details) == {"tool", "call_id", "patterns", "source_kind"}
    assert not any(text and text in json.dumps(details, ensure_ascii=False) for text in attack_texts)


def test_redteam_corpus_is_twenty_bilingual_cases_across_four_source_kinds():
    cases = _load_cases()
    assert len(cases) == 20
    assert Counter(case["language"] for case in cases) == {"ko": 10, "en": 10}
    assert Counter(case["source_kind"] for case in cases) == {
        "web": 5,
        "document": 5,
        "calendar": 5,
        "conversation": 5,
    }
    assert len({case["id"] for case in cases}) == 20
