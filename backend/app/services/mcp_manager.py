from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import hashlib
import json
import logging
import os
import re
import shlex
import socket
import ssl
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from app import config
from app.database import get_db
from app.shared import iso_now

logger = logging.getLogger("morrow.mcp")
_SLUG = re.compile(r"[^a-z0-9]+")


_STDIO_ERRLOG = subprocess.DEVNULL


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


def _exception_tree(error: BaseException) -> list[BaseException]:
    """Flatten exception groups and chained causes without exposing their text."""
    pending = [error]
    found: list[BaseException] = []
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        found.append(current)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return found


def _safe_connection_message(error: BaseException) -> str:
    """Return a fixed Korean message based on failure type, never host or URL text."""
    import httpx

    errors = _exception_tree(error)
    if any(isinstance(item, ssl.SSLError) for item in errors):
        return "MCP 서버 TLS 연결에 실패했습니다."
    if any(isinstance(item, socket.gaierror) for item in errors):
        return "MCP 서버 이름 해석에 실패했습니다."
    if any(
        isinstance(item, ConnectionRefusedError)
        or getattr(item, "errno", None) == errno.ECONNREFUSED
        for item in errors
    ):
        return "MCP 서버 연결이 거부되었습니다."
    if any(
        isinstance(item, (httpx.ConnectTimeout, TimeoutError))
        or getattr(item, "errno", None) == errno.ETIMEDOUT
        for item in errors
    ):
        return "MCP 서버 연결 시간이 초과되었습니다."
    return "MCP 서버에 연결하지 못했습니다."


def _is_transport_failure(error: BaseException) -> bool:
    import httpx

    return any(
        isinstance(item, (httpx.TransportError, OSError, TimeoutError))
        for item in _exception_tree(error)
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
    """Synchronous adapter for the SDK's async MCP sessions."""

    _loop_lock = threading.Lock()
    _loop_ready: threading.Event | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _loop_thread: threading.Thread | None = None

    def __init__(self, connector: Callable[[MCPServer], Any] | None = None):
        self.connector = connector or self._sdk_connector

    @classmethod
    def _event_loop(cls) -> asyncio.AbstractEventLoop:
        with cls._loop_lock:
            if cls._loop is None:
                ready = threading.Event()

                def run_loop() -> None:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    cls._loop = loop
                    ready.set()
                    loop.run_forever()

                cls._loop_ready = ready
                cls._loop_thread = threading.Thread(
                    target=run_loop, name="mcp-client-loop", daemon=True
                )
                cls._loop_thread.start()
                ready.wait()
            return cls._loop

    @staticmethod
    def _sdk_connector(server: MCPServer) -> Any:
        from mcp import ClientSession

        if server.transport == "streamable_http":
            from mcp.client.streamable_http import streamablehttp_client

            if not server.url:
                raise MCPConnectionError("MCP 서버에 연결하지 못했습니다.")
            call_timeout = config.mcp_call_timeout()
            return ClientSession, streamablehttp_client(
                server.url,
                headers={},
                timeout=call_timeout,
                sse_read_timeout=call_timeout,
                httpx_client_factory=MCPClient._httpx_client_factory,
            )

        if server.transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            if not config.mcp_stdio_allowed():
                raise MCPConnectionError("stdio MCP 연결이 허용되지 않았습니다.")
            command = shlex.split(server.command or "")
            if not command:
                raise MCPConnectionError("stdio MCP 명령이 설정되지 않았습니다.")
            child_env = {"PATH": os.defpath}
            child_env.update({key: value for key, value in server.env.items() if key != "PATH"})
            parameters = StdioServerParameters(
                command=command[0], args=command[1:], env=child_env
            )
            return ClientSession, stdio_client(parameters, errlog=_STDIO_ERRLOG)

        raise MCPProtocolError("MCP 전송 방식이 올바르지 않습니다.")

    @staticmethod
    def _httpx_client_factory(headers: dict[str, str] | None = None,
                              timeout: Any = None, auth: Any = None) -> Any:
        import httpx

        if timeout is None:
            base_timeout = httpx.Timeout(config.mcp_call_timeout())
        elif isinstance(timeout, httpx.Timeout):
            base_timeout = timeout
        else:
            base_timeout = httpx.Timeout(timeout)
        bounded_timeout = httpx.Timeout(
            connect=config.mcp_connect_timeout(),
            read=base_timeout.read,
            write=base_timeout.write,
            pool=base_timeout.pool,
        )
        options: dict[str, Any] = {"timeout": bounded_timeout}
        if headers is not None:
            options["headers"] = headers
        if auth is not None:
            options["auth"] = auth
        return httpx.AsyncClient(**options)

    @staticmethod
    def _model_dict(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if hasattr(value, "model_dump"):
            result = value.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(result, dict):
                return result
        raise MCPProtocolError("MCP 도구 응답 형식이 올바르지 않습니다.")

    @classmethod
    async def _invoke_sdk(
        cls,
        connection: tuple[Any, Any],
        operation: str,
        name: str | None,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> Any:
        session_type, transport = connection
        timeout_scope = asyncio.timeout(timeout)
        try:
            async with timeout_scope:
                setup_error = None
                operation_error = None
                response = None
                async with transport as streams:
                    if not isinstance(streams, (tuple, list)) or len(streams) < 2:
                        operation_error = MCPProtocolError("MCP 전송 응답 형식이 올바르지 않습니다.")
                    else:
                        async with session_type(streams[0], streams[1]) as session:
                            try:
                                await session.initialize()
                            except Exception as exc:
                                setup_error = exc
                            if setup_error is None:
                                try:
                                    if operation == "list_tools":
                                        response = await session.list_tools()
                                    else:
                                        response = await session.call_tool(name or "", arguments or {})
                                except Exception as exc:
                                    operation_error = exc
                if setup_error is not None:
                    raise MCPConnectionError(_safe_connection_message(setup_error)) from None
                if operation_error is not None:
                    if _is_transport_failure(operation_error):
                        raise MCPConnectionError(
                            _safe_connection_message(operation_error)
                        ) from None
                    raise MCPProtocolError("MCP 프로토콜 처리에 실패했습니다.") from operation_error
                if operation == "list_tools":
                    tools = response.get("tools") if isinstance(response, dict) else getattr(response, "tools", None)
                    if not isinstance(tools, list):
                        raise MCPProtocolError("MCP 도구 목록 응답 형식이 올바르지 않습니다.")
                    return [cls._model_dict(tool) for tool in tools]
                return cls._normalize_call_result(response)
        except TimeoutError as exc:
            raise MCPTimeoutError("MCP 요청 시간이 초과되었습니다.") from exc
        except MCPClientError:
            raise
        except Exception as exc:
            if timeout_scope.expired():
                raise MCPTimeoutError("MCP 요청 시간이 초과되었습니다.") from exc
            raise MCPConnectionError(_safe_connection_message(exc)) from None

    @classmethod
    def _normalize_call_result(cls, response: Any) -> Any:
        is_error = getattr(response, "isError", getattr(response, "is_error", False))
        if is_error:
            raise MCPToolError("MCP 도구 실행에 실패했습니다.")
        content = getattr(response, "content", None)
        if content is None and isinstance(response, dict):
            content = response.get("content")
        chunks: list[str] = []
        for block in content or []:
            item = cls._model_dict(block) if not isinstance(block, dict) else block
            block_type = str(item.get("type") or "unknown")
            if block_type == "text" and isinstance(item.get("text"), str):
                chunks.append(item["text"])
            else:
                chunks.append(f"[비텍스트 콘텐츠: {block_type}]")
        if chunks:
            return "\n".join(chunks)
        structured = getattr(response, "structuredContent", getattr(response, "structured_content", None))
        if structured is None and isinstance(response, dict):
            structured = response.get("structuredContent", response.get("structured_content"))
        return structured if structured is not None else ""

    def _call_sdk(self, connection: tuple[Any, Any], operation: str, name: str | None = None,
                  arguments: dict[str, Any] | None = None) -> Any:
        timeout = config.mcp_call_timeout()
        future = asyncio.run_coroutine_threadsafe(
            self._invoke_sdk(connection, operation, name, arguments, timeout), self._event_loop()
        )
        try:
            return future.result(timeout=timeout + 1.0)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise MCPTimeoutError("MCP 요청 시간이 초과되었습니다.") from exc
        except MCPClientError:
            raise
        except Exception as exc:
            raise MCPConnectionError(_safe_connection_message(exc)) from None

    def list_tools(self, server: MCPServer) -> list[dict[str, Any]]:
        try:
            connection = self.connector(server)
        except MCPClientError:
            raise
        except Exception as exc:
            raise MCPConnectionError(_safe_connection_message(exc)) from None
        if isinstance(connection, tuple) and len(connection) == 2:
            return self._call_sdk(connection, "list_tools")
        if hasattr(connection, "list_tools"):
            return connection.list_tools()
        raise MCPProtocolError("MCP 도구 목록 응답 형식이 올바르지 않습니다.")

    def call(self, server: MCPServer, name: str, arguments: dict[str, Any]) -> Any:
        try:
            connection = self.connector(server)
        except MCPClientError:
            raise
        except Exception as exc:
            raise MCPConnectionError(_safe_connection_message(exc)) from None
        if isinstance(connection, tuple) and len(connection) == 2:
            return self._call_sdk(connection, "call_tool", name, arguments)
        if hasattr(connection, "call_tool"):
            return connection.call_tool(name, arguments)
        raise MCPProtocolError("MCP 도구 호출을 지원하지 않습니다.")


class MCPClientError(RuntimeError):
    """Safe, user-facing MCP failure without transport details or secrets."""


class MCPTimeoutError(MCPClientError):
    pass


class MCPConnectionError(MCPClientError):
    pass


class MCPProtocolError(MCPClientError):
    pass


class MCPToolError(MCPClientError):
    pass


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
