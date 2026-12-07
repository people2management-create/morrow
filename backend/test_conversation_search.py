from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

import main as api
from app import config, database
from app.database import get_db, init_db
from app.routers import conversations as conversation_routes
from app.services.conversation_search import search_conversations
from app.shared import iso_now
from app.tools.base import ToolContext
from app.tools.builtin import _run_search_conversations, build_registry


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "search.sqlite3")
    init_db()
    return TestClient(api.app)


def _signup(client: TestClient, email: str) -> tuple[str, dict[str, str]]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    user = response.json()["user"]
    return user["id"], {"Authorization": f"Bearer {response.json()['token']}"}


def _conversation(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post("/api/conversations", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _insert_message(conversation_id: str, message_id: str, content: str, created_at: str = "2026-12-01T00:00:00+00:00"):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)",
            (message_id, conversation_id, "user", content, created_at),
        )


def test_0009_backfills_existing_messages_and_tracks_all_message_lifecycle_events(tmp_path, monkeypatch):
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    original_dir = config.APP_DIR / "app" / "migrations"
    for path in sorted(original_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        if path.name != "0009_message_search.sql":
            shutil.copy2(path, migrations_dir / path.name)
    monkeypatch.setattr(database, "MIGRATIONS_DIR", migrations_dir)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "legacy.sqlite3")
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES('owner','owner@example.com','hash','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES('legacy-conversation','owner','기존 대화','2026-01-01','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES('legacy-message','legacy-conversation','user','기존 환불 규정 기록','2026-01-01')"
        )
    shutil.copy2(original_dir / "0009_message_search.sql", migrations_dir / "0009_message_search.sql")
    init_db()
    init_db()
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE message_id='legacy-message'").fetchone()[0] == 1
        assert conn.execute("SELECT message_id FROM messages_fts WHERE messages_fts MATCH '환불*'").fetchone()[0] == "legacy-message"
        conn.execute("INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES('new-message','legacy-conversation','assistant','새로운 항공권 메모','2026-01-02')")
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '항공권*'").fetchone()[0] == 1
        conn.execute("UPDATE messages SET content='수정된 숙소 예약 메모' WHERE id='new-message'")
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '항공권*'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '숙소*'").fetchone()[0] == 1
        conn.execute("DELETE FROM messages WHERE id='new-message'")
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE message_id='new-message'").fetchone()[0] == 0
        conn.execute("DELETE FROM users WHERE id='owner'")
        assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0


def test_search_api_is_user_scoped_ranked_and_keeps_legacy_q_compatible(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    owner_id, owner_headers = _signup(client, "owner@example.com")
    _, other_headers = _signup(client, "other@example.com")
    weak = _conversation(client, owner_headers)
    strong = _conversation(client, owner_headers)
    other = _conversation(client, other_headers)
    _insert_message(weak, "weak-hit", "예전 대화에 환불 요청 확인 메모가 있습니다.")
    long_content = "참고용 일정 기록을 보관합니다. " * 8 + "항공권 환불 규정과 수수료를 정리했습니다."
    _insert_message(strong, "strong-hit", long_content, "2026-12-02T00:00:00+00:00")
    _insert_message(other, "private-hit", "항공권 환불 규정은 비공개입니다.")

    response = client.get("/api/search/conversations", params={"q": "환불 규정"}, headers=owner_headers)
    assert response.status_code == 200, response.text
    results = response.json()
    assert [item["conversation_id"] for item in results] == [strong, weak]
    assert all(item["conversation_id"] != other for item in results)
    assert results[0]["message_id"] == "strong-hit"
    assert len(results[0]["snippet"]) <= 160
    assert "환불" in results[0]["snippet"]
    assert isinstance(results[0]["score"], (int, float))

    legacy = client.get("/api/conversations", params={"q": "환불 규정"}, headers=owner_headers)
    assert legacy.status_code == 200
    assert {item["id"] for item in legacy.json()} == {strong}
    assert owner_id


def test_search_query_escaping_limits_and_deletion_cleanup(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _, headers = _signup(client, "search@example.com")
    conversation_id = _conversation(client, headers)
    _insert_message(conversation_id, "safety-hit", "일반적인 내용만 저장했습니다.")
    for query in ['" OR *', "* OR *", '" OR 환불', "OR *"]:
        response = client.get("/api/search/conversations", params={"q": query}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json() == []
    assert client.get("/api/search/conversations", params={"q": "x"}, headers=headers).status_code == 422
    assert client.get("/api/search/conversations", params={"q": "두 글자", "limit": 21}, headers=headers).status_code == 422
    assert client.delete(f"/api/conversations/{conversation_id}", headers=headers).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages_fts WHERE message_id='safety-hit'").fetchone()[0] == 0


def test_partial_korean_match_and_tool_schema_current_conversation_exclusion(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    user_id, headers = _signup(client, "tool-search@example.com")
    first = _conversation(client, headers)
    second = _conversation(client, headers)
    _insert_message(first, "first-hit", "프로젝트 마감일은 다음 금요일입니다.")
    _insert_message(second, "second-hit", "마감일 이후에 보고서를 전달합니다.")

    response = client.get("/api/search/conversations", params={"q": "프로젝트 마감"}, headers=headers)
    assert response.status_code == 200
    assert response.json()[0]["conversation_id"] == first

    registry = build_registry()
    expected_prefix = [
        "web_search",
        "read_document",
        "search_documents",
        "list_memories",
        "save_memory_proposal",
        "calendar_list_events",
        "calendar_propose_event",
        "generate_image",
        "current_time",
        "search_memories",
        "search_conversations",
    ]
    assert registry.names()[:len(expected_prefix) - 1] == expected_prefix[:-1]
    schema = next(tool["function"] for tool in registry.openai_tools() if tool["function"]["name"] == "search_conversations")
    assert schema["name"] == "search_conversations"
    assert schema["parameters"]["properties"]["exclude_current"]["default"] is True
    default_results = _run_search_conversations(
        ToolContext(user_id=user_id, conversation_id=first),
        {"query": "프로젝트 마감", "limit": 8, "exclude_current": True},
    )
    assert default_results.untrusted is True
    assert all(item["conversation_id"] != first for item in default_results.content)
    include_current = _run_search_conversations(
        ToolContext(user_id=user_id, conversation_id=first),
        {"query": "프로젝트 마감", "limit": 8, "exclude_current": False},
    )
    assert any(item["conversation_id"] == first for item in include_current.content)


def test_service_clamps_tool_limit_and_returns_no_results_for_punctuation_only(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    user_id, headers = _signup(client, "limit@example.com")
    conversation_id = _conversation(client, headers)
    _insert_message(conversation_id, "limit-hit", "검색 결과용 대화 전문입니다.")
    assert search_conversations(user_id, "!!!", 8) == []
    assert len(search_conversations(user_id, "검색 결과", 99)) == 1
