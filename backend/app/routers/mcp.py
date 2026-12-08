from __future__ import annotations
from typing import Any
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.shared import current_user
from app.services import mcp_manager

router = APIRouter()
class ServerInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    transport: str = "streamable_http"
    command: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, max_length=2000)
    env: dict[str, str] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list, max_length=100)
    enabled: bool = True
    confirmed: bool = False

@router.get("/api/mcp/servers")
def servers(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    if not mcp_manager.config.mcp_enabled(): return []
    return mcp_manager.list_servers(str(user["id"]))

@router.post("/api/mcp/servers")
def add_server(payload: ServerInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not mcp_manager.config.mcp_enabled(): raise HTTPException(status_code=404, detail="MCP가 꺼져 있습니다.")
    return mcp_manager.create_server(str(user["id"]), payload.model_dump(), is_admin=user.get("role") == "admin")

@router.delete("/api/mcp/servers/{server_id}")
def remove_server(server_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    mcp_manager.delete_server(str(user["id"]), server_id)
    return {"status": "deleted"}

@router.post("/api/mcp/servers/{server_id}/test")
def test_server(server_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    server = mcp_manager.get_server(str(user["id"]), server_id)
    try:
        tools = mcp_manager.discover(server)
    except mcp_manager.MCPClientError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=502, detail="MCP 서버 통신에 실패했습니다.") from None
    return {"server_id": server_id, "tools": [{"name": str(t.get("name", "")), "description": str(t.get("description", "")), "inputSchema": t.get("inputSchema", {})} for t in tools]}
