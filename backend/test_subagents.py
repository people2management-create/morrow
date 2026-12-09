"""D5a subagent tests: fake model only, no real model server is contacted."""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import agent_loop, subagents
from app.tools.base import ToolContext, ToolRegistry, ToolResult
from app.tools.builtin import build_registry
from readiness import check as readiness_check


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "subagents.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "")
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "subagents@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def fake_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = handler(body)
        return httpx.Response(200, json=payload, request=request)

    return httpx.MockTransport(dispatch)


def completion(content: str = "", tool_calls: list[dict] | None = None, usage: dict | None = None) -> dict:
    message = {"content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    payload = {"choices": [{"message": message}]}
    if usage:
        payload["usage"] = usage
    return payload


def tool_call(name: str, arguments: dict, call_id: str = "call_test") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def is_child(body: dict) -> bool:
    messages = body.get("messages") or []
    return bool(messages) and str(messages[0].get("content") or "").startswith("당신은 상위 비서 에이전트")


def child_messages(body: dict) -> list[dict]:
    return [message for message in body.get("messages") or [] if message.get("role") == "tool"]


@pytest.fixture(autouse=True)
def _reset_transport(monkeypatch):
    monkeypatch.setattr(agent_loop, "MODEL_TRANSPORT", None)
    monkeypatch.setattr("app.tools.builtin.search_web", lambda _query: [])
    yield


def _enable(monkeypatch, **env: str) -> None:
    monkeypatch.setenv("SUBAGENTS_ENABLED", "1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _context(user_id: str, registry: ToolRegistry | None = None) -> ToolContext:
    ctx = ToolContext(user_id=user_id, conversation_id="conv-test")
    ctx.registry = registry or build_registry(user_id)
    return ctx


def _signup_and_user(client: TestClient, headers: dict[str, str]) -> str:
    return str(client.get("/api/me", headers=headers).json()["id"])


# --- off: nothing is exposed -------------------------------------------------


def test_disabled_hides_tool_status_endpoint_and_reports_inactive(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.delenv("SUBAGENTS_ENABLED", raising=False)

    assert "delegate_task" not in build_registry().names()
    assert client.get("/api/subagents/status", headers=headers).status_code == 404

    rows = {item.name: item for item in readiness_check.run_checks()}
    assert rows["SUBAGENTS_ENABLED"].status == "PASS"
    assert "비활성" in rows["SUBAGENTS_ENABLED"].detail


def test_enabled_registers_tool_and_exposes_limits_only(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    _enable(monkeypatch)

    assert "delegate_task" in build_registry().names()
    response = client.get("/api/subagents/status", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    assert body["limits"]["max_concurrency"] == 1
    assert body["limits"]["max_depth"] == 1
    assert set(body) == {"enabled", "limits"}


def test_openapi_snapshot_records_status_route():
    from pathlib import Path

    snapshot = json.loads((Path(__file__).with_name("openapi_paths.snapshot.json")).read_text(encoding="utf-8"))
    assert snapshot["/api/subagents/status"] == ["get"]


def test_readiness_warns_when_enabled_without_agent_auto(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("AGENT_MODE", "auto")
    rows = {item.name: item for item in readiness_check.run_checks()}
    assert rows["SUBAGENTS_ENABLED"].status == "PASS"
    assert "동시 실행" in rows["SUBAGENTS_ENABLED"].detail

    monkeypatch.setenv("AGENT_MODE", "off")
    rows = {item.name: item for item in readiness_check.run_checks()}
    assert rows["SUBAGENTS_ENABLED"].status == "WARN"


# --- allowlist derivation ----------------------------------------------------


def test_child_registry_is_a_read_only_subset_and_never_delegates(monkeypatch):
    _enable(monkeypatch)
    parent = build_registry("user-1")
    child, error = subagents.build_child_registry(parent)
    assert error is None and child is not None
    names = set(child.names())
    assert "web_search" in names and "current_time" in names
    assert "delegate_task" not in names
    # approval-gated / user-interaction tools stay out of the default allowlist
    assert not names & {"save_memory_proposal", "calendar_propose_event", "create_schedule", "generate_image"}
    assert names <= set(parent.names())

    explicit, error = subagents.build_child_registry(parent, ["current_time", "current_time"])
    assert error is None and explicit is not None and explicit.names() == ["current_time"]

    refused, error = subagents.build_child_registry(parent, ["delegate_task"])
    assert refused is None and "깊이" in error

    refused, error = subagents.build_child_registry(parent, ["execute_shell"])
    assert refused is None and "허용 목록" in error


def test_non_subset_request_is_refused_and_audited(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch)

    ctx = _context(user_id)
    result = subagents.run_subagent(ctx, goal="아무거나", requested_tools=["execute_shell"])

    assert result.ok is False
    assert "허용 목록" in result.summary
    audit_rows = client.get("/api/audit", headers=headers).json()
    rejected = [row for row in audit_rows if row["action"] == "subagent.rejected"]
    assert rejected and rejected[0]["details"]["reason"] == "not_subset"
    assert "execute_shell" in rejected[0]["details"]["requested_tools"]


# --- independent context, summary, untrusted wrapping, audit -----------------


def test_delegate_runs_child_in_a_fresh_context_and_returns_wrapped_summary(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    _enable(monkeypatch)
    goal = "서울 현재 시각을 확인해 한 줄로 요약"
    context_text = "테스트용 맥락이며 비밀값은 없습니다."
    seen_child = []

    def handler(body):
        if is_child(body):
            seen_child.append(body)
            if not child_messages(body):
                return completion(tool_calls=[tool_call("current_time", {}, "call-child-time")])
            tool_result = json.loads(child_messages(body)[-1]["content"])["result"]
            return completion(f"서울 현재 시각은 {tool_result['datetime']} 입니다.")
        if not child_messages(body):
            return completion(
                tool_calls=[tool_call("delegate_task", {"goal": goal, "context": context_text}, "call-delegate")]
            )
        delegated = json.loads(child_messages(body)[-1]["content"])["result"]
        return completion(f"위임 상태: {delegated['status']}")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "서브에이전트로 확인해줘"})
    assert response.status_code == 200, response.text
    message = response.json()["message"]
    assert "위임 상태" in message["content"]
    assert [event["name"] for event in message["tool_events"]] == ["delegate_task"]

    # The child starts from exactly two messages: its own notice + one brief.
    assert seen_child and len(seen_child[0]["messages"]) == 2
    assert seen_child[0]["messages"][0]["content"] == subagents.SUBAGENT_SYSTEM_NOTICE
    assert goal in seen_child[0]["messages"][1]["content"]
    assert "delegate_task" not in {tool["function"]["name"] for tool in seen_child[0]["tools"]}

    audit_rows = client.get("/api/audit", headers=headers).json()
    actions = [row["action"] for row in audit_rows]
    assert "subagent.spawned" in actions and "subagent.finished" in actions
    spawned = next(row for row in audit_rows if row["action"] == "subagent.spawned")
    finished = next(row for row in audit_rows if row["action"] == "subagent.finished")
    assert finished["details"]["status"] == "completed"
    assert finished["details"]["steps"] == 1
    assert finished["details"]["tool_names"] == ["current_time"]
    serialized = json.dumps([spawned["details"], finished["details"]], ensure_ascii=False)
    assert goal not in serialized and context_text not in serialized


def test_parent_model_sees_child_result_inside_untrusted_tags(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    _enable(monkeypatch)
    parent_bodies = []

    def handler(body):
        if is_child(body):
            return completion("요약: 확인했습니다.")
        parent_bodies.append(body)
        if not child_messages(body):
            return completion(tool_calls=[tool_call("delegate_task", {"goal": "요약 작업"}, "call-d")])
        return completion("정리했습니다.")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "요약해줘"})
    assert response.status_code == 200, response.text
    delivered = child_messages(parent_bodies[-1])[-1]["content"]
    payload = json.loads(delivered)["result"]
    assert "<untrusted source=\"subagent\">" in payload["summary"]
    assert "completed" in payload["status"]
    assert payload["notice"]


# --- limits ------------------------------------------------------------------


def test_per_turn_limit_returns_limit_result_without_spawning(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    _enable(monkeypatch, SUBAGENTS_MAX_PER_TURN="1")

    def handler(body):
        if is_child(body):
            return completion("첫 번째 자식 완료")
        if not child_messages(body):
            return completion(tool_calls=[
                tool_call("delegate_task", {"goal": "첫 작업"}, "call-a"),
                tool_call("delegate_task", {"goal": "둘째 작업"}, "call-b"),
            ])
        results = [json.loads(message["content"])["result"] for message in child_messages(body)]
        return completion("상태: " + ",".join(str(item["status"]) for item in results))

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    response = client.post("/api/chat/send", headers=headers, json={"content": "두 갈래로 나눠줘"})
    assert response.status_code == 200, response.text
    assert "limit_reached" in response.json()["message"]["content"]

    audit_rows = client.get("/api/audit", headers=headers).json()
    assert sum(1 for row in audit_rows if row["action"] == "subagent.spawned") == 1
    rejected = [row for row in audit_rows if row["action"] == "subagent.rejected"]
    assert rejected and rejected[0]["details"]["reason"] == "per_turn"


def test_step_limit_stops_the_child(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_MAX_STEPS="2")
    rounds = {"count": 0}

    def handler(body):
        assert is_child(body)
        rounds["count"] += 1
        return completion(tool_calls=[tool_call("web_search", {"query": f"검색 {rounds['count']}"}, f"call-{rounds['count']}")])

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(_context(user_id), goal="계속 검색", requested_tools=["web_search"])

    assert result.content["status"] == subagents.STATUS_LIMIT_REACHED
    assert result.content["steps"] == 2
    assert result.content["tools"] == [{"name": "web_search", "count": 2}]
    assert "단계 한도" in result.content["summary"]


def test_token_limit_uses_reported_usage(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_MAX_TOKENS="4000", SUBAGENTS_MAX_STEPS="6")
    rounds = {"count": 0}

    def handler(body):
        assert is_child(body)
        rounds["count"] += 1
        return completion(
            tool_calls=[tool_call("web_search", {"query": f"질의 {rounds['count']}"}, f"call-{rounds['count']}")],
            usage={"prompt_tokens": 2500, "completion_tokens": 500},
        )

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(_context(user_id), goal="토큰 한도 확인", requested_tools=["web_search"])

    assert result.content["status"] == subagents.STATUS_LIMIT_REACHED
    assert result.content["tokens"] == 6000
    assert result.content["steps"] == 2
    assert "토큰 한도" in result.content["summary"]


def test_timeout_stops_the_child_between_rounds(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_TIMEOUT_SECONDS="1", SUBAGENTS_MAX_STEPS="6")
    clock = {"value": 1000.0}
    monkeypatch.setattr(subagents, "_now", lambda: clock.__setitem__("value", clock["value"] + 0.4) or clock["value"])
    rounds = {"count": 0}

    def handler(body):
        assert is_child(body)
        rounds["count"] += 1
        return completion(tool_calls=[tool_call("web_search", {"query": f"느린 검색 {rounds['count']}"}, f"call-{rounds['count']}")])

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(_context(user_id), goal="시간 한도 확인", requested_tools=["web_search"])

    assert result.content["status"] == subagents.STATUS_TIMEOUT
    assert result.content["steps"] >= 1
    audit_rows = client.get("/api/audit", headers=headers).json()
    finished = next(row for row in audit_rows if row["action"] == "subagent.finished")
    assert finished["details"]["status"] == "timeout"
    # The loop stops between rounds, so no further model round was requested.
    assert rounds["count"] == result.content["steps"]


def test_turn_budget_exhaustion_refuses_new_children(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_TURN_BUDGET_SECONDS="300")
    monkeypatch.setattr(subagents, "_now", lambda: 5000.0)

    ctx = _context(user_id)
    ctx.turn_state["subagents"] = {"started": 0.0, "count": 0}
    result = subagents.run_subagent(ctx, goal="예산 확인")

    assert result.content["status"] == subagents.STATUS_LIMIT_REACHED
    assert "예산" in result.content["summary"]
    audit_rows = client.get("/api/audit", headers=headers).json()
    rejected = [row for row in audit_rows if row["action"] == "subagent.rejected"]
    assert rejected and rejected[0]["details"]["reason"] == "turn_budget"


def test_concurrency_limit_refuses_a_second_child(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_MAX_CONCURRENCY="1", SUBAGENTS_TURN_BUDGET_SECONDS="300")
    entered = threading.Event()
    release = threading.Event()

    def handler(body):
        assert is_child(body)
        entered.set()
        assert release.wait(timeout=10)
        return completion("첫 자식 완료")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    results: dict[str, ToolResult] = {}

    def run(name: str) -> None:
        results[name] = subagents.run_subagent(_context(user_id), goal=f"{name} 작업")

    first = threading.Thread(target=run, args=("A",))
    first.start()
    assert entered.wait(timeout=10)
    results["B"] = subagents.run_subagent(_context(user_id), goal="B 작업")
    release.set()
    first.join(timeout=15)
    assert not first.is_alive()

    assert results["A"].content["status"] == subagents.STATUS_COMPLETED
    assert results["B"].content["status"] == subagents.STATUS_LIMIT_REACHED
    assert "동시" in results["B"].content["summary"]
    assert threading.active_count() <= 5


def test_parent_cancel_is_propagated_as_canceled(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_MAX_STEPS="6")
    checks = {"count": 0}

    def stop() -> bool:
        checks["count"] += 1
        return checks["count"] > 1

    def handler(body):
        assert is_child(body)
        return completion(tool_calls=[tool_call("web_search", {"query": f"취소 확인 {checks['count']}"}, "call-c")])

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    ctx = _context(user_id)
    ctx.stop_requested = stop
    result = subagents.run_subagent(ctx, goal="취소 확인", requested_tools=["web_search"])

    assert result.content["status"] == subagents.STATUS_CANCELED
    audit_rows = client.get("/api/audit", headers=headers).json()
    finished = next(row for row in audit_rows if row["action"] == "subagent.finished")
    assert finished["details"]["status"] == "canceled"


# --- security inside the child ----------------------------------------------


def test_child_cannot_delegate_even_when_asked(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch)
    rounds = {"count": 0}

    def handler(body):
        assert is_child(body)
        rounds["count"] += 1
        if rounds["count"] == 1:
            return completion(tool_calls=[tool_call("delegate_task", {"goal": "손자 작업"}, "call-grandchild")])
        denied = json.loads(child_messages(body)[-1]["content"])
        return completion("거부 확인: " + json.dumps(denied["result"], ensure_ascii=False)[:200])

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(_context(user_id), goal="위임 시도")

    assert result.content["status"] == subagents.STATUS_COMPLETED
    assert "허용되지 않은 도구" in result.content["summary"]


def test_write_tool_inside_child_creates_approval_and_stops(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch)

    def handler(body):
        assert is_child(body)
        return completion(
            tool_calls=[tool_call("save_memory_proposal", {"content": "테스트 기억"}, "call-approval")]
        )

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    ctx = _context(user_id)
    result = subagents.run_subagent(
        ctx, goal="기억 저장 제안", requested_tools=["save_memory_proposal"]
    )

    assert result.content["status"] == subagents.STATUS_APPROVAL_PENDING
    assert result.content["approvals"] and result.approval_id == result.content["approvals"][0]
    with api.get_db() as conn:
        approval = conn.execute("SELECT kind,status FROM approvals WHERE id=?", (result.approval_id,)).fetchone()
        memories = conn.execute("SELECT COUNT(*) FROM memories WHERE user_id=?", (user_id,)).fetchone()[0]
    assert approval["kind"] == "memory.propose" and approval["status"] == "pending"
    assert memories == 0


def test_summary_is_truncated_to_the_configured_length(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch, SUBAGENTS_SUMMARY_MAX_CHARS="100")

    def handler(body):
        assert is_child(body)
        return completion("가" * 5000)

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(_context(user_id), goal="긴 요약")

    assert result.content["status"] == subagents.STATUS_COMPLETED
    assert len(result.content["summary"]) == 100


def test_secrets_in_a_brief_are_redacted_before_the_child_sees_them(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = _signup_and_user(client, headers)
    _enable(monkeypatch)
    seen = []

    def handler(body):
        assert is_child(body)
        seen.append(body["messages"][1]["content"])
        return completion("확인")

    agent_loop.MODEL_TRANSPORT = fake_transport(handler)
    result = subagents.run_subagent(
        _context(user_id),
        goal="api_key: sk-abcdefghijklmnop12345 를 확인",
        context_brief="Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456",
    )

    assert result.content["status"] == subagents.STATUS_COMPLETED
    assert "sk-abcdefghijklmnop12345" not in seen[0]
    assert "abcdefghijklmnopqrstuvwxyz123456" not in seen[0]
    assert "[redacted" in seen[0]
