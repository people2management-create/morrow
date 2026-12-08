from __future__ import annotations
from typing import Any
from pydantic import BaseModel, ConfigDict
from app.services import mcp_manager
from app.tools.base import Tool, ToolContext, ToolResult

class MCPArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

def _schema(remote: dict[str, Any]) -> dict[str, Any]:
    schema = dict(remote.get("inputSchema") or remote.get("input_schema") or {"type": "object", "properties": {}})
    schema.setdefault("type", "object")
    schema["additionalProperties"] = False
    return schema

def _run(ctx: ToolContext, args: dict[str, Any], server: mcp_manager.MCPServer, remote_name: str) -> ToolResult:
    try:
        result = mcp_manager.call(server, remote_name, args)
    except mcp_manager.MCPClientError as exc:
        return ToolResult(False, {"error": str(exc)}, str(exc))
    except Exception as exc:
        return ToolResult(False, {"error": "MCP 도구를 호출하지 못했습니다."}, "MCP 도구 호출에 실패했습니다.")
    return ToolResult(True, result, "MCP 도구 결과를 받았습니다.", untrusted=True)

def _approval(ctx: ToolContext, args: dict[str, Any], server: mcp_manager.MCPServer, remote_name: str) -> ToolResult:
    from app.tools.builtin import _insert_approval
    approval_id = _insert_approval(ctx, "mcp.call", {"server_id": server.id, "tool": remote_name, "arguments": args})
    return ToolResult(True, {"status": "approval_pending", "approval_id": approval_id, "kind": "mcp.call"}, "MCP 호출은 사용자 승인 후 실행됩니다.", approval_id=approval_id, approval_kind="mcp.call", approval_preview={"label": "MCP 외부 도구 호출", "requires_review": True})

def build_mcp_tools(user_id: str, client: mcp_manager.MCPClient | None = None) -> list[Tool]:
    result = []
    for item in mcp_manager.exposed_tools(user_id, client):
        server, remote, name = item["server"], item["remote"], item["name"]
        read_only = bool(remote.get("annotations", {}).get("readOnlyHint")) and server.confirmed
        handler = lambda ctx, args, s=server, n=str(remote["name"]): _run(ctx, args, s, n)
        approval = None if read_only else (lambda ctx, args, s=server, n=str(remote["name"]): _approval(ctx, args, s, n))
        result.append(Tool(name, str(remote.get("description") or "외부 MCP 도구"), _schema(remote), "read" if read_only else "external", handler, MCPArgs, approval))
    return result
