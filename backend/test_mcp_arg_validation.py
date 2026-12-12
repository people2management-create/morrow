"""D12: local MCP argument schema check (``MCP_LOCAL_SCHEMA_CHECK``).

The MCP client is a fake that only records calls, so no MCP server or network is used.
"""

from __future__ import annotations

import json

import pytest

from app import config
from app.database import get_db, init_db
from app.services import approvals, mcp_manager
from app.tools import mcp_tools
from app.tools.base import ToolContext


USER_ID = "mcp-validation-user"

WRITE_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}


def _server(*, confirmed: bool = True) -> mcp_manager.MCPServer:
    return mcp_manager.MCPServer(
        id="synthetic-mcp-server",
        user_id=USER_ID,
        name="Validation Server",
        transport="streamable_http",
        command=None,
        url="https://example.test/mcp",
        env_encrypted=None,
        enabled=True,
        allowed_tools=(),
        confirmed=confirmed,
    )


def _remote(name: str, *, read_only: bool, schema: dict | None = None) -> dict:
    remote: dict = {"name": name, "description": "synthetic tool", "inputSchema": schema or WRITE_SCHEMA}
    if read_only:
        remote["annotations"] = {"readOnlyHint": True}
    return remote


@pytest.fixture
def fake_mcp(isolated_database, monkeypatch):
    """Expose one write and one read-only remote tool and record every client call."""
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (USER_ID, "mcp-validation@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )
    calls: list[dict] = []
    server = _server()
    exposed = [
        {"server": server, "remote": _remote("write_tool", read_only=False), "name": "mcp_validation__write_tool"},
        {"server": server, "remote": _remote("read_tool", read_only=True), "name": "mcp_validation__read_tool"},
    ]

    class FakeClient:
        pass

    def fake_exposed(user_id: str, client=None):
        return exposed

    def fake_call(server_arg, name, arguments, client=None):
        calls.append({"server_id": server_arg.id, "tool": name, "arguments": arguments})
        return "synthetic result"

    monkeypatch.setattr(mcp_manager, "exposed_tools", fake_exposed)
    monkeypatch.setattr(mcp_manager, "call", fake_call)
    tools = {tool.name: tool for tool in mcp_tools.build_mcp_tools(USER_ID, FakeClient())}
    return tools, calls


def _approvals() -> list[dict]:
    with get_db() as conn:
        rows = conn.execute("SELECT id,kind,status,payload_json FROM approvals ORDER BY created_at").fetchall()
    return [dict(row) for row in rows]


def _audit_actions() -> list[tuple[str, dict]]:
    with get_db() as conn:
        rows = conn.execute("SELECT action,details_json FROM audit_log ORDER BY created_at").fetchall()
    return [(row["action"], json.loads(row["details_json"] or "{}")) for row in rows]


def test_schema_check_defaults_to_off(monkeypatch):
    monkeypatch.delenv("MCP_LOCAL_SCHEMA_CHECK", raising=False)
    assert config.mcp_local_schema_check() == "0"


@pytest.mark.parametrize("value", ["warn", "1", "0", "off", "", "yes"])
def test_schema_check_reads_only_known_values(monkeypatch, value):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", value)
    expected = value if value in {"warn", "1"} else "0"
    assert config.mcp_local_schema_check() == expected


def test_off_mode_keeps_the_current_behavior(fake_mcp, monkeypatch):
    monkeypatch.delenv("MCP_LOCAL_SCHEMA_CHECK", raising=False)
    tools, calls = fake_mcp
    result = tools["mcp_validation__write_tool"].request_approval(ToolContext(USER_ID), {})

    assert result.ok is True
    assert result.approval_id
    assert calls == []
    assert len(_approvals()) == 1
    assert not [action for action, _ in _audit_actions() if action == "mcp.schema_warn"]


def test_warn_mode_records_a_code_only_audit_and_continues(fake_mcp, monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "warn")
    tools, calls = fake_mcp
    result = tools["mcp_validation__write_tool"].request_approval(
        ToolContext(USER_ID), {"query": "synthetic", "note": "synthetic-secret-value"}
    )

    assert result.ok is True
    assert result.approval_id
    assert calls == []
    warnings = [details for action, details in _audit_actions() if action == "mcp.schema_warn"]
    assert warnings == [
        {"server_id": "synthetic-mcp-server", "tool": "write_tool", "code": "unknown_keys"}
    ]
    assert "synthetic-secret-value" not in json.dumps(_audit_actions(), ensure_ascii=False)


def test_strict_mode_rejects_before_the_approval_card(fake_mcp, monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    tools, calls = fake_mcp
    result = tools["mcp_validation__write_tool"].request_approval(ToolContext(USER_ID), {})

    assert result.ok is False
    assert result.approval_id is None
    assert "필수 인자" in result.summary
    assert calls == []
    assert _approvals() == []


def test_strict_mode_rejects_unknown_keys_when_additional_properties_is_false(fake_mcp, monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    tools, calls = fake_mcp
    result = tools["mcp_validation__write_tool"].request_approval(
        ToolContext(USER_ID), {"query": "synthetic", "unexpected": True}
    )

    assert result.ok is False
    assert result.approval_id is None
    assert "모르는 인자" in result.summary
    assert calls == []
    assert _approvals() == []


def test_strict_mode_rejects_a_non_object_remote_schema(monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    result = mcp_tools._approval(
        ToolContext(USER_ID),
        {"query": "synthetic"},
        _server(),
        "write_tool",
        {"name": "write_tool", "inputSchema": {"type": "array"}},
    )

    assert result.ok is False
    assert result.approval_id is None
    assert "type" in result.summary


def test_strict_mode_allows_a_valid_call(fake_mcp, monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    tools, calls = fake_mcp
    result = tools["mcp_validation__write_tool"].request_approval(
        ToolContext(USER_ID), {"query": "synthetic"}
    )

    assert result.ok is True
    assert result.approval_id
    assert calls == []
    approvals = _approvals()
    assert len(approvals) == 1
    assert json.loads(approvals[0]["payload_json"])["arguments"] == {"query": "synthetic"}


def test_strict_mode_blocks_a_read_only_call_before_the_client(fake_mcp, monkeypatch):
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    tools, calls = fake_mcp
    tool = tools["mcp_validation__read_tool"]
    assert tool.risk == "read"
    assert tool.request_approval is None

    rejected = tool.run(ToolContext(USER_ID), {})
    assert rejected.ok is False
    assert calls == []

    accepted = tool.run(ToolContext(USER_ID), {"query": "synthetic"})
    assert accepted.ok is True
    assert accepted.untrusted is True
    assert calls == [{"server_id": "synthetic-mcp-server", "tool": "read_tool", "arguments": {"query": "synthetic"}}]


def test_external_run_never_reaches_the_client_before_approval(fake_mcp):
    """P1: a direct ``run`` of a non-read-only remote tool is blocked before the client."""
    tools, calls = fake_mcp
    tool = tools["mcp_validation__write_tool"]
    assert tool.risk == "external"
    assert tool.request_approval is not None

    blocked = tool.run(ToolContext(USER_ID), {"query": "synthetic"})
    assert blocked.ok is False
    assert "승인" in blocked.summary
    assert calls == []


def test_approved_call_still_reaches_the_client(fake_mcp, monkeypatch):
    """P1: the approval path (``mcp.call``) keeps performing the remote call."""
    tools, calls = fake_mcp
    # The fake client exposes a synthetic server that has no stored row to look up again.
    monkeypatch.setattr(mcp_manager, "get_server", lambda user_id, server_id: _server())
    pending = tools["mcp_validation__write_tool"].request_approval(
        ToolContext(USER_ID), {"query": "synthetic"}
    )
    assert pending.approval_id
    assert calls == []

    result = approvals.approve_approval(pending.approval_id, {"id": USER_ID})
    assert result["status"] == "approved"
    assert result["result"] == "synthetic result"
    assert calls == [
        {"server_id": "synthetic-mcp-server", "tool": "write_tool", "arguments": {"query": "synthetic"}}
    ]


def test_schema_problem_codes_are_stable():
    remote = {"name": "write_tool", "inputSchema": WRITE_SCHEMA}
    assert mcp_tools.schema_argument_problem(remote, {"query": "x"}) is None
    assert mcp_tools.schema_argument_problem(remote, {})[0] == "missing_required"
    assert mcp_tools.schema_argument_problem(remote, {"query": "x", "extra": 1})[0] == "unknown_keys"
    assert mcp_tools.schema_argument_problem({"inputSchema": {"type": "array"}}, {})[0] == "non_object_type"
    # A schema without additionalProperties=false tolerates unknown keys.
    permissive = {"inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}}
    assert mcp_tools.schema_argument_problem(permissive, {"query": "x", "extra": 1}) is None
    # No schema at all means nothing to check.
    assert mcp_tools.schema_argument_problem({}, {"anything": 1}) is None
