from __future__ import annotations

import asyncio
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import config
from app.routers import mcp as mcp_routes
from app.services import approvals, mcp_manager
from app.tools.base import ToolContext
from app.tools.mcp_tools import build_mcp_tools
from test_mcp_client import _setup


STUB = Path(__file__).parent / "test_support" / "stub_mcp_server.py"


def _stdio_server(
    *,
    pid_file: Path | None = None,
    allowed_tools: tuple[str, ...] = (),
    stderr_text: str | None = None,
) -> mcp_manager.MCPServer:
    command = [sys.executable, str(STUB)]
    if pid_file is not None:
        command.extend(["--pid-file", str(pid_file)])
    if stderr_text is not None:
        command.extend(["--stderr-text", stderr_text])
    return mcp_manager.MCPServer(
        id="synthetic-server",
        user_id="u1",
        name="Stub Server",
        transport="stdio",
        command=shlex.join(command),
        url=None,
        env_encrypted=None,
        enabled=True,
        allowed_tools=allowed_tools,
        confirmed=False,
    )


def _wait_for_process_exit(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_stdio_sdk_lists_calls_and_filters_tools(monkeypatch):
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    server = _stdio_server()
    client = mcp_manager.MCPClient()

    tools = client.list_tools(server)
    assert len(tools) == 3
    assert {item["name"] for item in tools} == {"echo", "slow", "fail"}
    assert client.call(server, "echo", {"text": "synthetic response"}) == "synthetic response"


def test_stdio_child_stderr_is_discarded(monkeypatch, capfd):
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    secret_text = "synthetic-private-stderr-marker"
    tools = mcp_manager.MCPClient().list_tools(_stdio_server(stderr_text=secret_text))
    captured = capfd.readouterr()
    assert len(tools) == 3
    assert secret_text not in captured.err


def test_exposed_tools_use_mcp_name_and_allowed_tool_filter(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    server = _stdio_server(allowed_tools=("echo",))
    item = mcp_manager.create_server(
        "u1",
        {
            "name": server.name,
            "transport": "stdio",
            "command": server.command,
            "allowed_tools": ["echo"],
        },
        is_admin=True,
    )
    exposed = mcp_manager.exposed_tools("u1", mcp_manager.MCPClient())
    assert len(exposed) == 1
    assert exposed[0]["remote"]["name"] == "echo"
    assert exposed[0]["name"] == "mcp_stub_server__echo"
    assert exposed[0]["server"].id == item["id"]


def test_stdio_is_denied_when_opt_in_setting_is_off(monkeypatch):
    monkeypatch.delenv("MCP_STDIO_ALLOWED", raising=False)
    with pytest.raises(mcp_manager.MCPConnectionError) as error:
        mcp_manager.MCPClient().list_tools(_stdio_server())
    assert str(error.value) == "stdio MCP 연결이 허용되지 않았습니다."


def test_slow_tool_times_out_and_child_process_is_reaped(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "0.3")
    pid_file = tmp_path / "stub.pid"
    server = _stdio_server(pid_file=pid_file)

    with pytest.raises(mcp_manager.MCPTimeoutError) as error:
        mcp_manager.MCPClient().call(server, "slow", {})

    assert str(error.value) == "MCP 요청 시간이 초과되었습니다."
    assert pid_file.exists()
    assert _wait_for_process_exit(int(pid_file.read_text(encoding="utf-8")))


def test_tool_error_and_connection_error_are_safe_korean(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    with pytest.raises(mcp_manager.MCPToolError) as tool_error:
        mcp_manager.MCPClient().call(_stdio_server(), "fail", {})
    assert str(tool_error.value) == "MCP 도구 실행에 실패했습니다."

    secret_path = tmp_path / "missing-server-binary"
    broken = _stdio_server()
    broken = mcp_manager.MCPServer(
        **{**broken.__dict__, "command": shlex.quote(str(secret_path))}
    )
    with pytest.raises(mcp_manager.MCPConnectionError) as connection_error:
        mcp_manager.MCPClient().list_tools(broken)
    assert str(connection_error.value) == "MCP 서버에 연결하지 못했습니다."
    assert str(secret_path) not in str(connection_error.value)


def test_sync_adapter_works_inside_an_already_running_event_loop(monkeypatch):
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    client = mcp_manager.MCPClient()
    server = _stdio_server()

    async def sync_route_like_call():
        return client.list_tools(server)

    tools = asyncio.run(sync_route_like_call())
    assert len(tools) == 3


def test_approval_executes_stdio_tool_and_tool_result_is_untrusted(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("MCP_STDIO_ALLOWED", "1")
    monkeypatch.setenv("MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    server = _stdio_server()
    created = mcp_manager.create_server(
        "u1",
        {"name": server.name, "transport": "stdio", "command": server.command},
        is_admin=True,
    )
    tools = build_mcp_tools("u1", mcp_manager.MCPClient())
    echo_tool = next(tool for tool in tools if tool.name == "mcp_stub_server__echo")
    context = ToolContext(user_id="u1")

    pending = echo_tool.request_approval(context, {"text": "approved synthetic response"})
    assert pending.approval_id
    result = approvals.approve_approval(pending.approval_id, {"id": "u1"})
    assert result["status"] == "approved"
    assert result["result"] == "approved synthetic response"

    called = echo_tool.run(context, {"text": "untrusted synthetic response"})
    assert called.ok is True
    assert called.content == "untrusted synthetic response"
    assert called.untrusted is True
    assert mcp_manager.get_server("u1", created["id"]).id == created["id"]


def test_mcp_timeout_config_defaults_to_fifteen_seconds(monkeypatch):
    monkeypatch.delenv("MCP_CALL_TIMEOUT", raising=False)
    assert config.mcp_call_timeout() == 15.0


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def test_streamable_http_uses_the_real_sdk_protocol(monkeypatch):
    monkeypatch.setenv("MCP_CALL_TIMEOUT", "5")
    port = _unused_local_port()
    process = subprocess.Popen(
        [sys.executable, str(STUB), "--transport", "streamable-http", "--port", str(port)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={"PATH": os.defpath},
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.skip("로컬 streamable HTTP MCP 스텁을 시작할 수 없는 실행 환경")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.skip("로컬 streamable HTTP MCP 스텁이 제한 시간 안에 준비되지 않음")

        server = mcp_manager.MCPServer(
            id="synthetic-http-server",
            user_id="u1",
            name="HTTP Stub",
            transport="streamable_http",
            command=None,
            url=f"http://127.0.0.1:{port}/mcp",
            env_encrypted=None,
            enabled=True,
            allowed_tools=(),
            confirmed=False,
        )
        client = mcp_manager.MCPClient()
        tools = client.list_tools(server)
        assert len(tools) == 3
        assert client.call(server, "echo", {"text": "local HTTP response"}) == "local HTTP response"
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


@pytest.mark.parametrize(
    ("error_type", "message"),
    [
        (mcp_manager.MCPTimeoutError, "MCP 요청 시간이 초과되었습니다."),
        (mcp_manager.MCPConnectionError, "MCP 서버에 연결하지 못했습니다."),
        (mcp_manager.MCPProtocolError, "MCP 프로토콜 처리에 실패했습니다."),
    ],
)
def test_connection_test_endpoint_returns_safe_cause_specific_502(
    monkeypatch, error_type, message
):
    server = _stdio_server()
    monkeypatch.setattr(mcp_manager, "get_server", lambda user_id, server_id: server)

    def fail_discovery(_server):
        raise error_type(message)

    monkeypatch.setattr(mcp_manager, "discover", fail_discovery)
    with pytest.raises(HTTPException) as error:
        mcp_routes.test_server("synthetic-server", {"id": "u1"})
    assert error.value.status_code == 502
    assert error.value.detail == message
