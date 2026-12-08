import sqlite3
from cryptography.fernet import Fernet
from app import config, database
from app.services import mcp_manager


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mcp.sqlite3")
    monkeypatch.setenv("MCP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MCP_ENABLED", "1")
    database.init_db()
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES('u1','one@test','x','now')")
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES('u2','two@test','x','now')")


def test_mcp_defaults_are_off(monkeypatch):
    monkeypatch.delenv("MCP_ENABLED", raising=False)
    monkeypatch.delenv("MCP_STDIO_ALLOWED", raising=False)
    monkeypatch.delenv("MCP_CALL_TIMEOUT", raising=False)
    assert config.mcp_enabled() is False
    assert config.mcp_stdio_allowed() is False
    assert config.mcp_call_timeout() == 15.0
    assert config.agent_max_tools_exposed() == 12


def test_server_secrets_are_encrypted_and_user_isolated(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    item = mcp_manager.create_server("u1", {"name": "Private Tools", "url": "https://mcp.test", "env": {"TOKEN": "synthetic-secret"}})
    assert "env" not in item and "env_encrypted" not in item
    assert mcp_manager.list_servers("u2") == []
    with sqlite3.connect(config.DB_PATH) as conn:
        stored = conn.execute("SELECT env_encrypted FROM mcp_servers").fetchone()[0]
    assert "synthetic-secret" not in stored
    assert mcp_manager.get_server("u1", item["id"]).env == {"TOKEN": "synthetic-secret"}


def test_fake_in_process_server_discovery_and_slug_collision(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    mcp_manager.create_server("u1", {"name": "My Server", "url": "https://mcp.test", "allowed_tools": ["lookup"]})
    server = mcp_manager.get_server("u1", mcp_manager.list_servers("u1")[0]["id"])
    class Fake:
        def __init__(self, _): pass
        def list_tools(self): return [{"name": "lookup", "description": "synthetic", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}}]
        def call_tool(self, name, args): return {"name": name, "args": args}
    client = mcp_manager.MCPClient(lambda _: Fake(None))
    assert mcp_manager.discover(server, client)[0]["name"] == "lookup"
    assert mcp_manager.call(server, "lookup", {"q": "test"}, client)["name"] == "lookup"
    assert mcp_manager.tool_name("a", "b", {"mcp_a__b"}) != "mcp_a__b"


def test_sdk_content_normalization_joins_text_and_hides_non_text_payload():
    result = mcp_manager.MCPClient._normalize_call_result(
        {
            "isError": False,
            "content": [
                {"type": "text", "text": "first"},
                {"type": "image", "data": "synthetic-private-payload"},
                {"type": "text", "text": "last"},
            ],
        }
    )
    assert result == "first\n[비텍스트 콘텐츠: image]\nlast"
    assert "synthetic-private-payload" not in result
