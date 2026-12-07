from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import main as api
from app import config
from app.services import sandbox_runner
from app.tools.base import ToolContext, ToolRegistry
from app.tools.builtin import build_registry
from app.tools.sandbox import build_sandbox_tool

EXPECTED_TOOL_PREFIX = [
    "web_search",
    "read_document",
    "search_documents",
    "list_memories",
    "save_memory_proposal",
    "calendar_list_events",
    "calendar_propose_event",
    "generate_image",
    "current_time",
    "search_memories",
    "search_conversations",
]


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sandbox.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "sandbox@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def get_user_id(client: TestClient, headers: dict[str, str]) -> str:
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = api.hashlib.sha256(token.encode()).hexdigest()
    with api.get_db() as conn:
        row = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
    return str(row[0])


def valid_args(**updates):
    args = {"language": "python", "code": "print('ok')"}
    args.update(updates)
    return args


def fake_output(**_kwargs) -> sandbox_runner.SandboxRunResult:
    return sandbox_runner.SandboxRunResult(stdout="ok\n", exit_code=0, duration_ms=8)


def test_sandbox_tool_is_not_registered_by_default(monkeypatch):
    monkeypatch.delenv("SANDBOX_ENABLED", raising=False)

    registry = build_registry()

    assert "run_code" not in registry
    assert registry.names()[:len(EXPECTED_TOOL_PREFIX)] == EXPECTED_TOOL_PREFIX


def test_tool_registration_uses_execute_risk_and_appends_only_when_enabled(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")

    registry = build_registry()

    assert registry.names()[:len(EXPECTED_TOOL_PREFIX)] == EXPECTED_TOOL_PREFIX
    assert registry.names()[len(EXPECTED_TOOL_PREFIX):] == ["run_code"]
    assert registry.get("run_code").risk == "execute"


def test_unknown_tool_risk_is_rejected(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    tool = build_sandbox_tool()
    tool.risk = "unsafe"  # type: ignore[assignment]

    with pytest.raises(ValueError, match="위험 등급"):
        ToolRegistry().register(tool)


def test_default_execution_request_waits_for_approval_and_runs_once_after_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "false")
    monkeypatch.setenv("SANDBOX_NETWORK", "none")
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = get_user_id(client, headers)
    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(kwargs)
        return sandbox_runner.SandboxRunResult(stdout="42\n", exit_code=0, duration_ms=12)

    monkeypatch.setattr(sandbox_runner, "run_code", fake_runner)
    tool = build_sandbox_tool()
    code = "print(6 * 7)"
    result = tool.request_approval(ToolContext(user_id=user_id, tool_call_id="call-1"), tool.validate_args(valid_args(code=code)))

    assert result is not None
    assert result.approval_kind == "code.run"
    assert result.approval_id
    assert calls == []

    listed = client.get("/api/approvals", headers=headers)
    assert listed.status_code == 200
    approval = next(item for item in listed.json() if item["id"] == result.approval_id)
    assert approval["status"] == "pending"
    assert approval["payload"]["code"] == code
    assert approval["payload"]["code_sha256"] == hashlib.sha256(code.encode()).hexdigest()
    assert approval["payload"]["output_bytes"] == config.sandbox_output_bytes()
    assert approval["influenced_by_untrusted"] is False
    assert calls == []

    approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["result"]["stdout"] == "42\n"
    assert len(calls) == 1

    replay = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert len(calls) == 1


def test_auto_run_requires_network_none_and_a_trusted_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "true")
    monkeypatch.setenv("SANDBOX_NETWORK", "none")
    client = make_client(tmp_path, monkeypatch)
    user_id = get_user_id(client, signup(client))
    calls: list[dict] = []

    def fake_runner(**kwargs):
        calls.append(kwargs)
        return fake_output(**kwargs)

    tool = build_sandbox_tool(runner=fake_runner)
    args = tool.validate_args(valid_args())
    trusted_result = tool.request_approval(ToolContext(user_id=user_id), args)
    assert trusted_result is not None and trusted_result.ok
    assert trusted_result.approval_id is None
    assert len(calls) == 1
    assert trusted_result.untrusted is True

    untrusted_result = tool.request_approval(ToolContext(user_id=user_id, untrusted_seen=True), args)
    assert untrusted_result is not None and untrusted_result.approval_id
    assert len(calls) == 1

    monkeypatch.setenv("SANDBOX_NETWORK", "bridge")
    bridged_result = tool.request_approval(ToolContext(user_id=user_id), args)
    assert bridged_result is not None and bridged_result.approval_id
    assert len(calls) == 1


def test_code_files_reject_absolute_and_traversal_paths(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    tool = build_sandbox_tool()

    for path in ("../secret.txt", "/etc/passwd", "folder//file.txt", "folder\\file.txt"):
        with pytest.raises(ValidationError):
            tool.validate_args(valid_args(files=[{"path": path, "content": "x"}]))


def test_code_and_files_have_size_limits(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    tool = build_sandbox_tool()

    with pytest.raises(ValidationError):
        tool.validate_args(valid_args(code="x" * (100 * 1024 + 1)))
    with pytest.raises(ValidationError):
        tool.validate_args(valid_args(files=[{"path": "large.txt", "content": "x" * (128 * 1024 + 1)}]))
    with pytest.raises(ValidationError):
        tool.validate_args(valid_args(files=[{"path": f"f{index}.txt", "content": "x" * 64 * 1024} for index in range(17)]))


def test_auto_run_result_marks_output_untrusted_and_reports_limits(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "true")
    monkeypatch.setenv("SANDBOX_NETWORK", "none")

    def fake_timeout_runner(**_kwargs):
        return sandbox_runner.SandboxRunResult(
            stdout="partial output",
            exit_code=-9,
            duration_ms=2500,
            stderr="warning output",
            timed_out=True,
            truncated=True,
        )

    tool = build_sandbox_tool(runner=fake_timeout_runner)
    result = tool.request_approval(ToolContext(user_id="test-user"), tool.validate_args(valid_args()))

    assert result is not None
    assert result.ok is False
    assert result.untrusted is True
    assert result.content["timed_out"] is True
    assert result.content["truncated"] is True
    assert result.content["stderr"] == "warning output"
    assert "시간 제한" in result.summary


def test_approval_rejects_changed_code_hash_without_running(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "false")
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = get_user_id(client, headers)
    calls: list[dict] = []
    monkeypatch.setattr(sandbox_runner, "run_code", lambda **kwargs: calls.append(kwargs) or fake_output(**kwargs))
    tool = build_sandbox_tool()
    result = tool.request_approval(
        ToolContext(user_id=user_id, tool_call_id="call-hash"),
        tool.validate_args(valid_args(code="print('approved')")),
    )

    assert result is not None and result.approval_id
    with api.get_db() as conn:
        row = conn.execute("SELECT payload_json FROM approvals WHERE id=?", (result.approval_id,)).fetchone()
        payload = json.loads(row["payload_json"])
        payload["code"] = "print('changed')"
        conn.execute(
            "UPDATE approvals SET payload_json=? WHERE id=?",
            (json.dumps(payload), result.approval_id),
        )

    response = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert response.status_code == 409
    assert calls == []


def test_approval_rejects_changed_output_limit_without_running(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "false")
    monkeypatch.setenv("SANDBOX_OUTPUT_BYTES", "1048576")
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    user_id = get_user_id(client, headers)
    calls: list[dict] = []
    monkeypatch.setattr(sandbox_runner, "run_code", lambda **kwargs: calls.append(kwargs) or fake_output(**kwargs))
    tool = build_sandbox_tool()
    result = tool.request_approval(ToolContext(user_id=user_id), tool.validate_args(valid_args()))

    assert result is not None and result.approval_id
    monkeypatch.setenv("SANDBOX_OUTPUT_BYTES", "2097152")
    response = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert response.status_code == 409
    assert calls == []


def test_missing_image_notice_is_returned_from_fake_runner(monkeypatch):
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "true")
    monkeypatch.setenv("SANDBOX_NETWORK", "none")
    notice = "샌드박스 이미지(python:3.12-slim)가 준비되지 않았습니다. 운영자가 준비해야 합니다. 자동 다운로드는 하지 않습니다."

    def missing_image_runner(**_kwargs):
        raise sandbox_runner.SandboxError(notice)

    tool = build_sandbox_tool(runner=missing_image_runner)
    result = tool.request_approval(ToolContext(user_id="test-user"), tool.validate_args(valid_args()))

    assert result is not None
    assert result.ok is False
    assert notice in result.summary


def test_approval_handler_is_registered():
    from app.services.approvals import APPROVAL_HANDLERS

    assert "code.run" in APPROVAL_HANDLERS.kinds()
