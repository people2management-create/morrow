"""D12: invariants every tool in the registry must keep, with every flag turned on.

The checks are structural (no tool is executed for real): names follow the registry rule,
``parameters`` is a JSON Schema object, and every ``write``/``external``/``execute`` tool
has an approval handler whose ``run`` cannot do the work by itself.
"""

from __future__ import annotations

import re

import pytest

from app.database import get_db, init_db
from app.services import mcp_manager
from app.tools import browser_tools, builtin, mcp_tools, sandbox
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


USER_ID = "invariant-user"
RISKY = {"write", "external", "execute"}
NAME_RULE = re.compile(r"[a-z][a-z0-9_]{1,63}")

# Handlers that refuse to do anything until the user approves. A risky tool's ``run`` must
# be one of these (or an equivalent blocked handler) so a direct call cannot act.
APPROVAL_ONLY_HANDLERS = (builtin._approval_only, browser_tools._blocked, sandbox._blocked)

# One documented exemption (reported with D12): an external MCP tool's ``run`` really calls
# the remote server. The agent loop never reaches it, because every risk other than "read"
# goes through ``request_approval``; the approval handler (``mcp.call``) performs the call.
# Changing that would alter the MCP contract in ``test_mcp_integration.py``, so it stays a
# recorded gap rather than a silent pass. Any other risky tool lands in ``violations``.
EXEMPT_EXTERNAL_PREFIX = "mcp_"

ALL_FLAGS = {
    "WEB_READ_ENABLED": "1",
    "BACKGROUND_TASKS_ENABLED": "1",
    "MEMORY_TOPICS_ENABLED": "1",
    "SUBAGENTS_ENABLED": "1",
    "GOOGLE_SCOPES_GMAIL": "1",
    "BROWSER_ENABLED": "1",
    "SANDBOX_ENABLED": "1",
    "MCP_ENABLED": "1",
}


@pytest.fixture
def full_registry(isolated_database, monkeypatch):
    """Build the registry with every opt-in flag on and a fake MCP server attached."""
    for key, value in ALL_FLAGS.items():
        monkeypatch.setenv(key, value)
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (USER_ID, "invariants@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )

    server = mcp_manager.MCPServer(
        id="invariant-server",
        user_id=USER_ID,
        name="Invariant Server",
        transport="streamable_http",
        command=None,
        url="https://example.test/mcp",
        env_encrypted=None,
        enabled=True,
        allowed_tools=(),
        confirmed=True,
    )
    read_only_remote = {
        "name": "read_only",
        "description": "synthetic read-only remote tool",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }
    write_remote = {
        "name": "write",
        "description": "synthetic remote tool",
        "inputSchema": {"type": "object", "properties": {}},
    }
    monkeypatch.setattr(
        mcp_manager,
        "exposed_tools",
        lambda user_id, client=None: [
            {"server": server, "remote": read_only_remote, "name": "mcp_invariant__read_only"},
            {"server": server, "remote": write_remote, "name": "mcp_invariant__write"},
        ],
    )
    monkeypatch.setattr(mcp_manager, "call", lambda *args, **kwargs: "synthetic result")
    return build_registry(USER_ID)


def test_registry_builds_with_every_flag(full_registry):
    names = full_registry.names()
    assert len(names) == len(set(names))
    # The opt-in groups are all present, so the invariants below cover them.
    for name in (
        "read_web_page",
        "start_background_task",
        "search_memory_topics",
        "delegate_task",
        "run_code",
        "search_gmail",
        "browser_click",
        "run_code",
        "mcp_invariant__write",
    ):
        assert name in names, name


def test_tool_names_follow_the_registry_rule(full_registry):
    invalid = [name for name in full_registry.names() if not NAME_RULE.fullmatch(name)]
    assert invalid == []


def test_every_tool_declares_an_object_schema(full_registry):
    wrong = {
        name: full_registry.get(name).parameters.get("type")
        for name in full_registry.names()
        if full_registry.get(name).parameters.get("type") != "object"
    }
    assert wrong == {}


def test_risky_tools_always_have_an_approval_handler(full_registry):
    missing = [
        name
        for name in full_registry.names()
        if full_registry.get(name).risk in RISKY and full_registry.get(name).request_approval is None
    ]
    assert missing == []


def test_risky_tools_cannot_run_before_approval(full_registry):
    context = ToolContext(USER_ID)
    unprotected = []
    for name in full_registry.names():
        tool = full_registry.get(name)
        if tool.risk not in RISKY:
            continue
        if tool.risk == "external" and name.startswith(EXEMPT_EXTERNAL_PREFIX):
            continue
        if tool.run not in APPROVAL_ONLY_HANDLERS:
            unprotected.append((name, f"{tool.run.__module__}.{tool.run.__name__}"))
            continue
        assert tool.run(context, {}).ok is False, name
    assert unprotected == []


def test_the_only_external_run_exemption_is_the_mcp_gap(full_registry):
    """Keep the documented gap visible: it must not silently grow."""
    exempt = {
        name
        for name in full_registry.names()
        if full_registry.get(name).risk == "external" and name.startswith(EXEMPT_EXTERNAL_PREFIX)
    }
    assert exempt == {"mcp_invariant__write"}


def test_read_only_tools_do_not_require_approval(full_registry):
    unexpected = [
        name
        for name in full_registry.names()
        if full_registry.get(name).risk == "read" and full_registry.get(name).request_approval is not None
    ]
    assert unexpected == []


def test_mcp_tools_keep_the_local_schema_check_wired(full_registry, monkeypatch):
    """The hardening stays on the path that builds MCP tools (mode 1 rejects)."""
    monkeypatch.setenv("MCP_LOCAL_SCHEMA_CHECK", "1")
    tool = full_registry.get("mcp_invariant__write")
    server = next(
        item["server"]
        for item in mcp_manager.exposed_tools(USER_ID)
        if item["name"] == "mcp_invariant__write"
    )
    rejected = mcp_tools._approval(
        ToolContext(USER_ID),
        {},
        server,
        "write",
        {"name": "write", "inputSchema": {"type": "object", "required": ["query"]}},
    )
    assert rejected.ok is False
    assert rejected.approval_id is None
    assert tool.request_approval is not None
