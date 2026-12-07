from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from app import config
from app.database import get_db
from app.shared import iso_now

logger = logging.getLogger("morrow.mcp")
_SLUG = re.compile(r"[^a-z0-9]+")


def _cipher() -> Fernet:
    key = config.mcp_encryption_key()
    if not key:
        raise HTTPException(status_code=503, detail="MCP 비밀 암호화 키가 설정되지 않았습니다.")
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise HTTPException(status_code=503, detail="MCP_ENCRYPTION_KEY는 Fernet 키여야 합니다.") from exc


def _slug(value: str) -> str:
    result = _SLUG.sub("_", value.lower()).strip("_") or "server"
    return result[:48]


def tool_name(server: str, tool: str, used: set[str] | None = None) -> str:
    base = f"mcp_{_slug(server)}__{_slug(tool)}"
    base = base[:64]
    if used is None or base not in used:
        return base
    digest = hashlib.sha256(f"{server}\0{tool}".encode()).hexdigest()[:8]
    return f"{base[:55]}_{digest}"[:64]


def _encrypt_env(value: dict[str, str]) -> str:
    return _cipher().encrypt(json.dumps(value, ensure_ascii=False).encode()).decode()


def _decrypt_env(value: str | None) -> dict[str, str]:
    if not value:
        return {}
    try:
        result = json.loads(_cipher().decrypt(value.encode()))
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="MCP 서버 비밀을 복호화할 수 없습니다.") from exc
    return {str(k): str(v) for k, v in result.items()} if isinstance(result, dict) else {}


@dataclass(frozen=True)
class MCPServer:
    id: str
    user_id: str | None
    name: str
    transport: str
    command: str | None
    url: str | None
    env_encrypted: str | None
    enabled: bool
    allowed_tools: tuple[str, ...]
    confirmed: bool

    @property
    def env(self) -> dict[str, str]:
        return _decrypt_env(self.env_encrypted)


def _row_to_server(row: Any) -> MCPServer:
    try:
        allowed = json.loads(row["allowed_tools_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        allowed = []
    return MCPServer(
        id=str(row["id"]), user_id=row["user_id"], name=str(row["name"]),
        transport=str(row["transport"]), command=row["command"], url=row["url"],
        env_encrypted=row["env_encrypted"], enabled=bool(row["enabled"]),
        allowed_tools=tuple(str(x) for x in allowed if isinstance(x, str)), confirmed=bool(row["confirmed"]),
    )


def list_servers(user_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,user_id,name,transport,command,url,enabled,allowed_tools_json,confirmed,created_at,updated_at "
            "FROM mcp_servers WHERE user_id IS NULL OR user_id=? ORDER BY name,id", (user_id,)
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        item["confirmed"] = bool(item["confirmed"])
        item["allowed_tools"] = json.loads(item.pop("allowed_tools_json") or "[]")
        result.append(item)
    return result


def create_server(user_id: str, payload: dict[str, Any], *, is_admin: bool = False) -> dict[str, Any]:
    transport = str(payload.get("transport", "streamable_http"))
    if transport not in {"stdio", "streamable_http"}:
        raise HTTPException(status_code=422, detail="transport는 stdio 또는 streamable_http여야 합니다.")
    if transport == "stdio" and (not config.mcp_stdio_allowed() or not is_admin):
        raise HTTPException(status_code=403, detail="stdio MCP 서버는 관리자와 MCP_STDIO_ALLOWED=1이 필요합니다.")
    if transport == "streamable_http" and not str(payload.get("url", "")).strip():
        raise HTTPException(status_code=422, detail="streamable_http 서버에는 URL이 필요합니다.")
    import secrets
    server_id = secrets.token_hex(16)
    now = iso_now()
    allowed = [str(x) for x in payload.get("allowed_tools", []) if str(x).strip()]
    env = {str(k): str(v) for k, v in (payload.get("env") or {}).items()}
    encrypted = _encrypt_env(env) if env else None
    with get_db() as conn:
        conn.execute(
            "INSERT INTO mcp_servers(id,user_id,name,transport,command,url,env_encrypted,enabled,allowed_tools_json,confirmed,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (server_id, user_id, str(payload.get("name", "MCP 서버")).strip()[:100], transport,
             str(payload.get("command", "")).strip() or None, str(payload.get("url", "")).strip() or None,
             encrypted, int(bool(payload.get("enabled", True))), json.dumps(allowed, ensure_ascii=False),
             int(bool(payload.get("confirmed", False))), now, now),
        )
    return next(item for item in list_servers(user_id) if item["id"] == server_id)


def get_server(user_id: str, server_id: str) -> MCPServer:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM mcp_servers WHERE id=? AND (user_id IS NULL OR user_id=?)", (server_id, user_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="MCP 서버를 찾을 수 없습니다.")
    return _row_to_server(row)


def delete_server(user_id: str, server_id: str) -> None:
    with get_db() as conn:
        changed = conn.execute("DELETE FROM mcp_servers WHERE id=? AND user_id=?", (server_id, user_id)).rowcount
    if not changed:
        raise HTTPException(status_code=404, detail="MCP 서버를 찾을 수 없습니다.")


class MCPClient:
    """Small injectable seam; production uses the SDK, tests provide an in-process fake."""
    def __init__(self, connector: Callable[[MCPServer], Any] | None = None):
        self.connector = connector or self._sdk_connector

    @staticmethod
    def _sdk_connector(server: MCPServer) -> Any:
        # Imported only when MCP is enabled and a connection is requested.
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        if server.transport != "streamable_http":
            raise RuntimeError("stdio 연결은 안전한 관리자 설정에서만 실행할 수 있습니다.")
        return ClientSession, streamablehttp_client(server.url, headers={})

    def list_tools(self, server: MCPServer) -> list[dict[str, Any]]:
        connection = self.connector(server)
        if hasattr(connection, "list_tools"):
            return connection.list_tools()
        if isinstance(connection, tuple) and len(connection) == 2:
            raise RuntimeError("MCP SDK 비동기 세션은 비동기 어댑터에서 사용해야 합니다.")
        return []

    def call(self, server: MCPServer, name: str, arguments: dict[str, Any]) -> Any:
        connection = self.connector(server)
        if hasattr(connection, "call_tool"):
            return connection.call_tool(name, arguments)
        raise RuntimeError("MCP 연결이 도구 호출을 지원하지 않습니다.")


def discover(server: MCPServer, client: MCPClient | None = None) -> list[dict[str, Any]]:
    return (client or MCPClient()).list_tools(server)


def exposed_tools(user_id: str, client: MCPClient | None = None) -> list[dict[str, Any]]:
    if not config.mcp_enabled():
        return []
    found: list[dict[str, Any]] = []
    for item in list_servers(user_id):
        if not item["enabled"]:
            continue
        server = get_server(user_id, item["id"])
        try:
            for remote in discover(server, client):
                remote_name = str(remote.get("name", ""))
                if not remote_name or (server.allowed_tools and remote_name not in server.allowed_tools):
                    continue
                found.append({"server": server, "remote": remote, "name": tool_name(server.name, remote_name, {x["name"] for x in found})})
        except Exception:
            logger.warning("MCP server discovery failed: %s", server.id)
    return found[: config.agent_max_tools_exposed()]


def call(server: MCPServer, name: str, arguments: dict[str, Any], client: MCPClient | None = None) -> Any:
    return (client or MCPClient()).call(server, name, arguments)
