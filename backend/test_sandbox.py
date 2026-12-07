from __future__ import annotations

import os

import pytest

from app import config
from app.database import get_db, init_db
from app.services import sandbox_runner
from app.services.approvals import approve_approval
from app.tools.base import Tool, ToolContext, ToolRegistry
from app.tools.builtin import build_registry
from app.tools.sandbox import RunCodeArgs, request_code_run


def test_execute_risk_is_allowed_and_unknown_risk_is_rejected():
    registry = ToolRegistry()
    registry.register(Tool("run_code", "sandbox", {"type": "object"}, "execute", lambda *_: None, RunCodeArgs))
    with pytest.raises(ValueError):
        registry.register(Tool("bad_tool", "bad", {"type": "object"}, "unsafe", lambda *_: None, RunCodeArgs))  # type: ignore[arg-type]


def test_disabled_sandbox_is_not_registered(monkeypatch):
    monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
    assert "run_code" not in build_registry().names()


def test_request_creates_approval_without_running_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sandbox.sqlite3")
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,datetime('now'))", ("user-1", "u1@example.com", "hash"))
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setattr("app.tools.sandbox.run_code", lambda *args, **kwargs: pytest.fail("runner called before approval"))
    result = request_code_run(ToolContext("user-1", "conversation-1"), {"language": "python", "code": "print(1)"})
    assert result.approval_kind == "code.run"
    with get_db() as conn:
        row = conn.execute("SELECT kind,status FROM approvals").fetchone()
    assert tuple(row) == ("code.run", "pending")


def test_approval_executes_fake_runner_once_and_replay_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sandbox.sqlite3")
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,datetime('now'))", ("user-1", "u1@example.com", "hash"))
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    requested = request_code_run(ToolContext("user-1"), {"language": "python", "code": "print(1)"})
    calls = []
    monkeypatch.setattr(sandbox_runner, "run_code", lambda *args, **kwargs: calls.append(args) or sandbox_runner.SandboxResult(True, "1\n", "", 0, 2))
    first = approve_approval(requested.approval_id, {"id": "user-1"})
    replay = approve_approval(requested.approval_id, {"id": "user-1"})
    assert first["result"]["stdout"] == "1\n"
    assert replay["idempotent_replay"] is True
    assert len(calls) == 1


def test_auto_run_requires_network_none_and_no_untrusted(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "sandbox-auto.sqlite3")
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,datetime('now'))", ("user-1", "u1@example.com", "hash"))
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_AUTO_RUN", "true")
    monkeypatch.setenv("SANDBOX_NETWORK", "none")
    monkeypatch.setattr("app.tools.sandbox.run_code", lambda *args, **kwargs: sandbox_runner.SandboxResult(True, "ok", "", 0, 1))
    result = request_code_run(ToolContext("user-1", untrusted_seen=False), {"language": "python", "code": "1"})
    assert result.approval_id is None
    assert result.untrusted is True
    result = request_code_run(ToolContext("user-1", untrusted_seen=True), {"language": "python", "code": "1"})
    assert result.approval_kind == "code.run"
    monkeypatch.setenv("SANDBOX_NETWORK", "host")
    result = request_code_run(ToolContext("user-1"), {"language": "python", "code": "1"})
    assert result.approval_kind == "code.run"


def test_code_and_file_path_limits():
    with pytest.raises(ValueError):
        RunCodeArgs(language="python", code="x" * (100 * 1024 + 1))
    with pytest.raises(ValueError, match="상대 경로"):
        sandbox_runner.validate_files([{"path": "../secret", "content": "x"}])
    with pytest.raises(ValueError, match="상대 경로"):
        sandbox_runner.validate_files([{"path": "/etc/passwd", "content": "x"}])


def test_runner_command_isolated_and_no_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(sandbox_runner.shutil, "which", lambda _: "/usr/bin/docker")
    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return type("P", (), {"returncode": 0 if len(calls) == 1 else 1, "stdout": b"", "stderr": b"missing"})()
    monkeypatch.setattr(sandbox_runner.subprocess, "run", fake_run)
    result = sandbox_runner.DockerSandboxRunner().run(["python", "-c", "print(1)"], 1, language="python")
    assert result.exit_code == 1
    docker = calls[0][0] + (calls[1][0] if len(calls) > 1 else [])
    assert "--network" in docker and "none" in docker
    assert "--privileged" not in docker
    assert not any("docker.sock:/" in str(item) for item in docker)
    assert all(kwargs.get("shell") is not True for _, kwargs in calls)


def test_missing_image_is_operator_message(monkeypatch):
    monkeypatch.setattr(sandbox_runner.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(sandbox_runner.subprocess, "run", lambda *args, **kwargs: type("P", (), {"returncode": 1, "stdout": b"", "stderr": b"no image"})())
    result = sandbox_runner.DockerSandboxRunner().run(["python", "-c", "1"], 1, language="python")
    assert result.error == "샌드박스 이미지가 준비되지 않았습니다. 운영자가 준비해야 합니다."
