from __future__ import annotations
import logging
from typing import Any
from pydantic import BaseModel, ConfigDict
from app import config
from app.database import get_db
from app.services import mcp_manager
from app.shared import audit
from app.tools.base import Tool, ToolContext, ToolResult

logger = logging.getLogger("morrow.backend")

class MCPArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

def _schema(remote: dict[str, Any]) -> dict[str, Any]:
    schema = dict(remote.get("inputSchema") or remote.get("input_schema") or {"type": "object", "properties": {}})
    schema.setdefault("type", "object")
    schema["additionalProperties"] = False
    return schema

def _remote_input_schema(remote: dict[str, Any]) -> dict[str, Any]:
    schema = remote.get("inputSchema") or remote.get("input_schema")
    return schema if isinstance(schema, dict) else {}

def schema_argument_problem(remote: dict[str, Any], args: dict[str, Any]) -> tuple[str, str] | None:
    """Check one MCP call against the declared remote schema (D12, no new dependency).

    Only three rules are read from the remote schema: the top-level ``type`` must be an
    object, every declared ``required`` key must be present, and when the server sets
    ``additionalProperties: false`` no key outside ``properties`` may be sent. Returns
    ``(code, message)`` so the audit record carries a code instead of user values.
    """
    schema = _remote_input_schema(remote)
    if not schema:
        return None
    declared_type = schema.get("type")
    if declared_type is not None and declared_type != "object":
        return ("non_object_type", "MCP 도구 스키마의 최상위 type이 object가 아니어서 호출하지 않았습니다.")
    required = schema.get("required")
    if isinstance(required, list):
        missing = [str(key) for key in required if isinstance(key, str) and key not in args]
        if missing:
            return ("missing_required", "MCP 도구의 필수 인자가 빠졌습니다: " + ", ".join(missing[:5]))
    if schema.get("additionalProperties") is False:
        properties = schema.get("properties")
        known = set(properties) if isinstance(properties, dict) else set()
        unknown = sorted(str(key) for key in args if str(key) not in known)
        if unknown:
            return ("unknown_keys", "MCP 도구가 모르는 인자를 받았습니다: " + ", ".join(unknown[:5]))
    return None

def _audit_schema_warning(ctx: ToolContext, server: mcp_manager.MCPServer, remote_name: str, code: str) -> None:
    """Warn mode leaves a code-only audit record (no argument values) and proceeds."""
    logger.warning("MCP argument schema warning (%s) for tool %s", code, remote_name)
    try:
        with get_db() as conn:
            audit(
                conn,
                ctx.user_id,
                "mcp.schema_warn",
                {"server_id": server.id, "tool": remote_name[:64], "code": code},
            )
    except Exception:  # noqa: BLE001 - a warning must never block the call
        logger.warning("MCP schema warning audit could not be stored")

def _schema_rejection(problem: tuple[str, str]) -> ToolResult:
    """Mode 1 turns the problem into an ordinary tool error before anything runs."""
    _, message = problem
    return ToolResult(False, {"error": message}, message)

def _check_arguments(ctx: ToolContext, args: dict[str, Any], server: mcp_manager.MCPServer, remote_name: str, remote: dict[str, Any]) -> ToolResult | None:
    """Return a rejection result when ``MCP_LOCAL_SCHEMA_CHECK=1`` forbids this call."""
    problem = schema_argument_problem(remote, args)
    if problem is None:
        return None
    mode = config.mcp_local_schema_check()
    if mode == "1":
        return _schema_rejection(problem)
    if mode == "warn":
        _audit_schema_warning(ctx, server, remote_name, problem[0])
    return None

def _run(ctx: ToolContext, args: dict[str, Any], server: mcp_manager.MCPServer, remote_name: str, remote: dict[str, Any] | None = None) -> ToolResult:
    rejected = _check_arguments(ctx, args, server, remote_name, remote or {})
    if rejected is not None:
        return rejected
    try:
        result = mcp_manager.call(server, remote_name, args)
    except mcp_manager.MCPClientError as exc:
        return ToolResult(False, {"error": str(exc)}, str(exc))
    except Exception as exc:
        return ToolResult(False, {"error": "MCP 도구를 호출하지 못했습니다."}, "MCP 도구 호출에 실패했습니다.")
    return ToolResult(True, result, "MCP 도구 결과를 받았습니다.", untrusted=True)

def _blocked_external_run(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    """Refuse a direct ``run`` of an external MCP tool.

    A remote tool that is not annotated read-only is reached only through the approval
    card: the agent loop hands ``request_approval`` to the user and ``mcp.call`` performs
    the remote call once approved. Its ``run`` handler therefore never calls the server,
    so a direct handler call cannot turn into an unapproved remote call.
    """
    message = "외부 MCP 도구는 사용자 승인을 거친 뒤 mcp.call 경로로만 실행됩니다."
    return ToolResult(False, {"error": message}, message)

def _approval(ctx: ToolContext, args: dict[str, Any], server: mcp_manager.MCPServer, remote_name: str, remote: dict[str, Any] | None = None) -> ToolResult:
    rejected = _check_arguments(ctx, args, server, remote_name, remote or {})
    if rejected is not None:
        return rejected
    from app.tools.builtin import _insert_approval
    approval_id = _insert_approval(ctx, "mcp.call", {"server_id": server.id, "tool": remote_name, "arguments": args})
    return ToolResult(True, {"status": "approval_pending", "approval_id": approval_id, "kind": "mcp.call"}, "MCP 호출은 사용자 승인 후 실행됩니다.", approval_id=approval_id, approval_kind="mcp.call", approval_preview={"label": "MCP 외부 도구 호출", "requires_review": True})

def build_mcp_tools(user_id: str, client: mcp_manager.MCPClient | None = None) -> list[Tool]:
    result = []
    for item in mcp_manager.exposed_tools(user_id, client):
        server, remote, name = item["server"], item["remote"], item["name"]
        read_only = bool(remote.get("annotations", {}).get("readOnlyHint")) and server.confirmed
        if read_only:
            handler = lambda ctx, args, s=server, n=str(remote["name"]), r=remote: _run(ctx, args, s, n, r)
            risk = "read"
            approval = None
        else:
            # Only the approved ``mcp.call`` path may reach the remote server (P1).
            handler = _blocked_external_run
            risk = "external"
            approval = lambda ctx, args, s=server, n=str(remote["name"]), r=remote: _approval(ctx, args, s, n, r)
        result.append(Tool(name, str(remote.get("description") or "외부 MCP 도구"), _schema(remote), risk, handler, MCPArgs, approval))
    return result
