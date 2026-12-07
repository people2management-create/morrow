from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config, database
from app.database import get_db
from app.routers import chat as chat_routes
from app.services import embeddings, memory_index, rag
from app.services.memory_search import search_memories
from app.shared import ChatInput
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


@pytest.fixture(autouse=True)
def reset_embedding_circuit_breaker(monkeypatch):
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.delenv("EMBEDDINGS_API_KEY", raising=False)
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str) -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user = client.get("/api/me", headers=headers)
    assert user.status_code == 200, user.text
    return headers, str(user.json()["id"])


def insert_memory(
    user_id: str,
    memory_id: str,
    content: str,
    *,
    status: str = "active",
    updated_at: str = "2026-12-07T00:00:00+00:00",
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
            "VALUES(?,?,?,?,?,?,?)",
            (memory_id, user_id, content, "테스트", updated_at, updated_at, status),
        )


def require_sqlite_vec() -> None:
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")


def setup_fake_embeddings(monkeypatch: pytest.MonkeyPatch, vector_for_text) -> None:
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-memory-embeddings.test/v1")

    def fake_post(url, *, headers, json, timeout):
        vectors = [vector_for_text(str(text)) for text in json["input"]]
        payload = {
            "data": [
                {"index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)


def test_migration_0008_preserves_memories_backfills_fts_and_is_idempotent(tmp_path, monkeypatch):
    database_path = tmp_path / "pre-memory-search.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    old_migrations = [
        "0001_initial_schema.sql",
        "0002_tool_calls.sql",
        "0003_document_chunks.sql",
        "0005_auth_hardening.sql",
    ]
    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        for name in old_migrations:
            conn.executescript((database.MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO schema_migrations VALUES(?,?,?)",
            [(1, old_migrations[0], "2026-01-01"), (2, old_migrations[1], "2026-01-01"),
             (3, old_migrations[2], "2026-01-01"), (5, old_migrations[3], "2026-01-01")],
        )
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES('u','u@example.com','hash','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at) "
            "VALUES('legacy','u','좋아하는 커피는 아메리카노다','기존 기억','2026-01-01','2026-01-01')"
        )

    database.init_db()
    database.init_db()

    with sqlite3.connect(database_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
        assert {"kind", "status", "source_message_id", "last_used_at", "use_count"} <= columns
        assert conn.execute(
            "SELECT kind,status,source_message_id,last_used_at,use_count FROM memories WHERE id='legacy'"
        ).fetchone() == ("fact", "active", None, None, 0)
        assert conn.execute(
            "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ?", ('"커피"*',)
        ).fetchall() == [("legacy",)]
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=8").fetchall() == [(8,)]
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone() == (1,)
        conn.execute("UPDATE memories SET content='선호하는 차는 녹차다' WHERE id='legacy'")
        assert conn.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH ?", ('"커피"*',)
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ?", ('"녹차"*',)
        ).fetchall() == [("legacy",)]
        conn.execute("DELETE FROM memories WHERE id='legacy'")
        assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone() == (0,)


def test_memory_api_fields_status_filters_and_crud_fts(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "memory-api@example.com")

    created_response = client.post(
        "/api/memories", headers=headers, json={"content": "좋아하는 커피는 아이스 아메리카노다"}
    )
    assert created_response.status_code == 200, created_response.text
    created = created_response.json()
    assert created["status"] == "active" and created["kind"] == "fact"
    assert created["source_message_id"] is None and created["last_used_at"] is None
    assert created["use_count"] == 0
    assert [row["id"] for row in client.get("/api/memories", headers=headers).json()] == [created["id"]]
    assert search_memories(user_id, "아이스 커피")[0]["id"] == created["id"]

    changed = client.put(
        f"/api/memories/{created['id']}", headers=headers, json={"content": "좋아하는 차는 녹차다"}
    )
    assert changed.status_code == 200 and changed.json()["content"] == "좋아하는 차는 녹차다"
    assert search_memories(user_id, "커피") == []
    assert search_memories(user_id, "녹차")[0]["id"] == created["id"]

    insert_memory(user_id, "proposed-memory", "비공개 제안 문구 알파", status="proposed")
    insert_memory(user_id, "archived-memory", "비공개 보관 문구 베타", status="archived")
    assert client.get("/api/memories", headers=headers).json()[0]["id"] == created["id"]
    assert client.get("/api/memories?status=proposed", headers=headers).json()[0]["id"] == "proposed-memory"
    assert client.get("/api/memories?status=archived", headers=headers).json()[0]["id"] == "archived-memory"
    assert client.get("/api/memories?status=unknown", headers=headers).status_code == 422

    assert client.delete(f"/api/memories/{created['id']}", headers=headers).json() == {"status": "deleted"}
    assert search_memories(user_id, "녹차") == []
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id=?", (created["id"],)).fetchone()[0] == 0


def test_proposed_and_archived_memories_never_enter_prompt_or_tools(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "memory-status@example.com")
    insert_memory(user_id, "active-memory", "평소 답변은 간결한 한국어로 작성한다")
    insert_memory(user_id, "proposal-secret", "제안전용비밀어휘오렌지", status="proposed")
    insert_memory(user_id, "archive-secret", "보관전용비밀어휘자주", status="archived")

    assert search_memories(user_id, "제안전용비밀어휘오렌지") == []
    assert search_memories(user_id, "보관전용비밀어휘자주") == []
    context = chat_routes.prepare_chat(
        ChatInput(content="제안전용비밀어휘오렌지"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    assert "제안전용비밀어휘오렌지" not in context["memory_context"]
    assert "보관전용비밀어휘자주" not in context["memory_context"]
    assert context["memory_ids"] == []

    registry = build_registry()
    names = registry.names()
    assert "search_memories" in names
    existing_tools = [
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
    ]
    assert [name for name in names if name in existing_tools] == existing_tools
    search_tool = registry.get("search_memories")
    assert search_tool.risk == "read"
    assert set(search_tool.parameters["properties"]) == {"query", "limit"}
    assert search_tool.validate_args({"query": "비밀어휘", "limit": 5}) == {"query": "비밀어휘", "limit": 5}
    list_result = registry.get("list_memories").run(ToolContext(user_id), {})
    search_result = search_tool.run(ToolContext(user_id), {"query": "비밀어휘오렌지", "limit": 5})
    assert "proposal-secret" not in json.dumps(list_result.content, ensure_ascii=False)
    assert "archive-secret" not in json.dumps(list_result.content, ensure_ascii=False)
    assert "제안전용비밀어휘오렌지" not in json.dumps(search_result.content, ensure_ascii=False)
    assert "보관전용비밀어휘자주" not in json.dumps(search_result.content, ensure_ascii=False)
    disabled = search_tool.run(ToolContext(user_id, memory_enabled=False), {"query": "한국어", "limit": 5})
    assert disabled.content == []


def test_recent_fallback_is_bounded_active_only_and_updates_usage(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    monkeypatch.setenv("MEMORY_FALLBACK_RECENT", "20")
    _, user_id = signup(client, "memory-fallback@example.com")
    for index in range(25):
        insert_memory(
            user_id,
            f"recent-{index:02d}",
            f"일치하지 않는 기억 {index}",
            updated_at=f"2026-12-07T00:{index:02d}:00+00:00",
        )
    insert_memory(user_id, "recent-proposed", "최근 제안 기억", status="proposed")
    insert_memory(user_id, "recent-archived", "최근 보관 기억", status="archived")

    context = chat_routes.prepare_chat(
        ChatInput(content="여행 날짜는 언제인가요"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    assert len(context["memory_ids"]) == 20
    assert set(context["memory_ids"]) == {f"recent-{index:02d}" for index in range(5, 25)}
    assert all("recent-proposed" != memory_id and "recent-archived" != memory_id for memory_id in context["memory_ids"])
    assert "최근 제안 기억" not in context["memory_context"]
    assert "최근 보관 기억" not in context["memory_context"]
    with get_db() as conn:
        used = conn.execute(
            "SELECT COUNT(*),MIN(use_count),MAX(use_count),MIN(last_used_at) "
            "FROM memories WHERE user_id=? AND status='active' AND use_count=1",
            (user_id,),
        ).fetchone()
        assert used[0] == 20 and used[1] == used[2] == 1 and used[3] is not None

    disabled = chat_routes.prepare_chat(
        ChatInput(content="아무 질문"), {"id": user_id, "memory_enabled": False}, legacy_search=False
    )
    assert disabled["memory_ids"] == [] and disabled["memory_context"] == ""


def test_stream_meta_reports_injected_memory_ids(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "memory-meta@example.com")
    memory = client.post(
        "/api/memories", headers=headers, json={"content": "좋아하는 커피는 아이스 아메리카노다"}
    ).json()
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths: iter(["기억을 확인했습니다."]))

    response = client.post("/api/chat/stream", headers=headers, json={"content": "좋아하는 커피가 뭐야?"})
    assert response.status_code == 200, response.text
    events = []
    for block in response.text.strip().split("\n\n"):
        event = "message"
        data = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data.append(line.split(":", 1)[1].strip())
        if data:
            events.append((event, json.loads("\n".join(data))))
    meta = next(payload for name, payload in events if name == "meta")
    assert meta["memory_ids"] == [memory["id"]]
    with get_db() as conn:
        used = conn.execute(
            "SELECT use_count,last_used_at FROM memories WHERE id=? AND user_id=?",
            (memory["id"], user_id),
        ).fetchone()
        assert used["use_count"] == 1 and used["last_used_at"]


def test_vector_search_retrieves_related_memory_from_100_and_omits_irrelevant(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "memory-vector-topk@example.com")
    setup_fake_embeddings(
        monkeypatch,
        lambda text: [1.0, 0.0, 0.0] if "커피" in text or "아메리카노" in text else [0.0, 1.0, 0.0],
    )
    monkeypatch.setattr(config, "rag_vector_max_distance", lambda: 1.0)
    insert_memory(user_id, "coffee-memory", "내가 좋아하는 커피는 아이스 아메리카노다")
    assert memory_index.index_memory("coffee-memory", user_id)
    for index in range(99):
        memory_id = f"irrelevant-{index:03d}"
        insert_memory(user_id, memory_id, f"무관한 주제 메모 {index}")
        assert memory_index.index_memory(memory_id, user_id)

    hits = search_memories(user_id, "내가 좋아하는 커피?", top_k=5)
    assert hits and hits[0]["id"] == "coffee-memory"
    assert len(hits) <= 5
    assert {hit["id"] for hit in hits} == {"coffee-memory"}


def test_vector_search_expands_candidates_past_other_users(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    _, owner_id = signup(client, "memory-vector-owner@example.com")
    _, other_id = signup(client, "memory-vector-other@example.com")
    setup_fake_embeddings(
        monkeypatch,
        lambda text: [1.0, 0.0, 0.0] if "semantic query" in text
        else [0.99, 0.0, 0.0] if "private neighbor" in text
        else [0.75, 0.0, 0.0],
    )
    monkeypatch.setattr(config, "rag_vector_max_distance", lambda: 1.0)
    for index in range(120):
        memory_id = f"private-neighbor-{index:03d}"
        insert_memory(other_id, memory_id, f"private neighbor {index}")
        assert memory_index.index_memory(memory_id, other_id)
    insert_memory(owner_id, "owner-semantic-memory", "owner concept not lexically matching")
    assert memory_index.index_memory("owner-semantic-memory", owner_id)

    hits = search_memories(owner_id, "semantic query", top_k=1)
    assert [hit["id"] for hit in hits] == ["owner-semantic-memory"]
    assert "private neighbor" not in json.dumps(hits, ensure_ascii=False)


def test_fts_search_survives_disabled_embeddings_and_open_circuit(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "memory-vector-circuit@example.com")
    setup_fake_embeddings(monkeypatch, lambda _: [1.0, 0.0, 0.0])
    insert_memory(user_id, "coffee-circuit", "좋아하는 커피는 아메리카노다")
    assert memory_index.index_memory("coffee-circuit", user_id)

    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    hits = search_memories(user_id, "커피")
    assert [hit["id"] for hit in hits] == ["coffee-circuit"]

    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-memory-embeddings.test/v1")
    breaker = embeddings._CircuitBreaker()
    for _ in range(config.embeddings_breaker_failures()):
        breaker.record_failure()
    monkeypatch.setattr(embeddings, "_breaker", breaker)
    monkeypatch.setattr(
        embeddings.httpx,
        "post",
        lambda *args, **kwargs: pytest.fail("open embedding circuit must not call the provider"),
    )
    hits = search_memories(user_id, "커피")
    assert [hit["id"] for hit in hits] == ["coffee-circuit"]


def test_memory_delete_and_account_delete_remove_vectors_and_fts(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "memory-delete-owner@example.com")
    _, other_id = signup(client, "memory-delete-other@example.com")
    setup_fake_embeddings(monkeypatch, lambda _: [1.0, 0.0, 0.0])

    first = client.post(
        "/api/memories", headers=owner_headers, json={"content": "삭제하면 사라질 기억"}
    ).json()
    insert_memory(other_id, "other-stays", "다른 계정의 기억은 남는다")
    assert memory_index.index_memory("other-stays", other_id)
    assert first["id"]

    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0] == 2
    deleted = client.delete(f"/api/memories/{first['id']}", headers=owner_headers)
    assert deleted.status_code == 200
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM memory_vectors WHERE memory_id=?", (first["id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memory_id=?", (first["id"],)).fetchone()[0] == 0

    second = client.post(
        "/api/memories", headers=owner_headers, json={"content": "계정 삭제 시 없어질 기억"}
    ).json()
    assert second["id"] and memory_index.index_memory(second["id"], owner_id)
    deleted_account = client.delete("/api/account", headers=owner_headers)
    assert deleted_account.status_code == 200, deleted_account.text
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        assert [row[0] for row in conn.execute("SELECT memory_id FROM memory_vectors")] == ["other-stays"]
        assert [row[0] for row in conn.execute("SELECT memory_id FROM memories_fts")] == ["other-stays"]


def test_approved_memory_proposal_is_indexed_after_commit(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "memory-approval@example.com")
    setup_fake_embeddings(monkeypatch, lambda _: [1.0, 0.0, 0.0])
    tool = build_registry().get("save_memory_proposal")
    proposed = tool.request_approval(ToolContext(user_id), {"content": "승인 뒤 색인되는 기억"})
    assert proposed.approval_id

    response = client.post(f"/api/approvals/{proposed.approval_id}/approve", headers=headers)
    assert response.status_code == 200, response.text
    memory_id = response.json()["result"]["memory_id"]
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        assert [row[0] for row in conn.execute("SELECT memory_id FROM memory_vectors")] == [memory_id]
    assert search_memories(user_id, "승인 뒤 색인되는 기억")[0]["id"] == memory_id


def test_memory_backfill_is_bounded_and_active_only(tmp_path, monkeypatch):
    require_sqlite_vec()
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "memory-backfill@example.com")
    setup_fake_embeddings(monkeypatch, lambda _: [1.0, 0.0, 0.0])
    monkeypatch.setenv("MEMORY_BACKFILL_LIMIT", "2")
    for memory_id in ("backfill-a", "backfill-b", "backfill-c"):
        insert_memory(user_id, memory_id, f"활성 백필 {memory_id}")
    insert_memory(user_id, "backfill-proposed", "제안은 백필하지 않음", status="proposed")

    assert memory_index.backfill_missing_memory_vectors() == 2
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        indexed = {row[0] for row in conn.execute("SELECT memory_id FROM memory_vectors")}
        assert len(indexed) == 2 and "backfill-proposed" not in indexed
    assert memory_index.backfill_missing_memory_vectors() == 1
    assert memory_index.backfill_missing_memory_vectors() == 0
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        indexed = {row[0] for row in conn.execute("SELECT memory_id FROM memory_vectors")}
        assert indexed == {"backfill-a", "backfill-b", "backfill-c"}



def test_memory_backfill_is_registered_with_rag_hook():
    assert memory_index.backfill_missing_memory_vectors in rag._backfill_hooks
