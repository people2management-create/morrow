from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import chat as chat_routes
from app.routers import memories as memory_routes
from app.services import memory_propose
from app.services.memory_propose import ProposalTask
from app.services.memory_search import search_memories
from app.shared import ChatInput
from app.tools import builtin
from app.tools.base import ToolContext


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory-propose.sqlite3")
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


def create_source_turn(user_id: str, conversation_id: str, message_id: str, content: str = "사용자 원문만 기록") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            (conversation_id, user_id, "테스트 대화", "2026-12-08T00:00:00+00:00", "2026-12-08T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)",
            (message_id, conversation_id, "user", content, "2026-12-08T00:00:00+00:00"),
        )


def insert_memory(user_id: str, memory_id: str, content: str, *, status: str = "active", created_at: str = "2026-12-08T00:00:00+00:00") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,kind,status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (memory_id, user_id, content, "테스트", created_at, created_at, "fact", status),
        )


def test_auto_propose_defaults_off_and_does_not_enqueue(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    monkeypatch.delenv("MEMORY_AUTO_PROPOSE", raising=False)
    _, user_id = signup(client, "propose-off@example.com")
    submitted = []
    monkeypatch.setattr(memory_propose._dispatcher, "submit", submitted.append)
    assert config.memory_auto_propose_enabled() is False
    assert memory_propose.enqueue_memory_proposal(
        user_id=user_id,
        conversation_id="conversation",
        source_message_id="message",
        user_message="나는 평소 한국어 답변을 선호합니다.",
        memory_enabled=True,
    ) is False
    assert submitted == []


def test_extract_uses_only_user_message_and_filters_sensitive_candidates(monkeypatch):
    user_message = "저는 평일 오전에 집중해서 일하는 편입니다."
    captured = {}
    monkeypatch.setattr(config, "memory_propose_timeout", lambda: 7.5)

    def fake_model_request(messages):
        captured["messages"] = messages
        return "https://model.invalid/v1/chat/completions", {}, {"messages": messages, "temperature": 0.4}

    def fake_post(url, *, headers, json, timeout):
        captured["timeout"] = timeout
        captured["body"] = json
        response_text = {
            "memories": [
                {"content": "평일 오전에 집중해서 일하는 편이다", "kind": "preference"},
                {"content": "주민등록번호 900101-1234567", "kind": "fact"},
                {"content": "나는 한국어 답변을 선호한다", "kind": "preference"},
                {"content": "세 번째 후보는 턴 상한으로 저장하지 않는다", "kind": "fact"},
            ]
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": jsonlib.dumps(response_text)}}]},
            request=httpx.Request("POST", url),
        )

    import json as jsonlib

    monkeypatch.setattr(memory_propose, "_model_request", fake_model_request)
    monkeypatch.setattr(memory_propose.httpx, "post", fake_post)
    candidates = memory_propose._extract_candidates(user_message)
    assert [item["kind"] for item in candidates] == ["preference", "preference"]
    assert len(candidates) == 2
    assert captured["messages"][1] == {"role": "user", "content": user_message}
    assert len(captured["messages"]) == 2
    assert captured["timeout"] == 7.5
    assert captured["body"]["temperature"] == 0
    assert memory_propose._extract_candidates("내 비밀번호는 secret-1234 입니다.") == []


def test_process_saves_only_safe_unique_proposals_and_keeps_them_unsearchable(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "proposal-store@example.com")
    conversation_id, source_id = "source-conversation", "source-message"
    create_source_turn(user_id, conversation_id, source_id)
    insert_memory(user_id, "active-duplicate", "저는 평소 한국어로 간결한 답변을 선호합니다")
    insert_memory(user_id, "proposal-duplicate", "저는 주말에는 자전거를 타는 것을 좋아합니다", status="proposed")
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setattr(config, "memory_propose_daily_max", lambda: 10)
    monkeypatch.setattr(
        memory_propose,
        "_extract_candidates",
        lambda _text: [
            {"content": "저는 평소 한국어로 간결한 답변을 선호합니다.", "kind": "preference"},
            {"content": "저는 주말에는 자전거를 타는 것을 좋아합니다.", "kind": "preference"},
            {"content": "저는 비밀번호를 안전하게 보관합니다", "kind": "fact"},
            {"content": "저는 주중 저녁에 수영하는 것을 좋아합니다", "kind": "preference"},
            {"content": "저는 아침에 차를 마시는 것을 좋아합니다", "kind": "preference"},
        ],
    )

    memory_propose._process_task(ProposalTask(user_id, conversation_id, source_id, "사용자 메시지"))

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,content,source,status,kind,source_message_id FROM memories "
            "WHERE user_id=? AND source='AI 자동 제안' ORDER BY content",
            (user_id,),
        ).fetchall()
        audit_rows = conn.execute(
            "SELECT action,details_json FROM audit_log WHERE user_id=? AND action='memory.proposed'",
            (user_id,),
        ).fetchall()
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memory_vectors'"
        ).fetchone() is None
    assert len(rows) == 2
    assert all(row["status"] == "proposed" and row["source_message_id"] == source_id for row in rows)
    assert {row["kind"] for row in rows} == {"preference"}
    assert len(audit_rows) == 2
    assert "저는 주말에는 자전거" not in json.dumps([dict(row) for row in rows], ensure_ascii=False)
    proposal_ids = {str(row["id"]) for row in rows}
    for row in rows:
        hits = search_memories(user_id, row["content"])
        assert proposal_ids.isdisjoint(str(hit["id"]) for hit in hits)
        context = chat_routes.prepare_chat(ChatInput(content=row["content"]), {"id": user_id, "memory_enabled": True}, legacy_search=False)
        assert proposal_ids.isdisjoint(context["memory_ids"])
        assert row["content"] not in context["memory_context"]
    tool_context = ToolContext(user_id=user_id, conversation_id=conversation_id, memory_enabled=True)
    listed = builtin._run_list_memories(tool_context, {}).content
    searched = builtin._run_search_memories(tool_context, {"query": "주말에 수영", "limit": 20}).content
    assert proposal_ids.isdisjoint(str(item["id"]) for item in listed)
    assert proposal_ids.isdisjoint(str(item["id"]) for item in searched)


def test_daily_cap_is_atomic_and_failure_audit_has_no_source_text(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "proposal-cap@example.com")
    conversation_id, source_id = "cap-conversation", "cap-source"
    create_source_turn(user_id, conversation_id, source_id)
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setattr(config, "memory_propose_daily_max", lambda: 1)
    monkeypatch.setattr(
        memory_propose,
        "_extract_candidates",
        lambda _text: [
            {"content": "저는 퇴근 후 산책을 즐기는 편입니다", "kind": "preference"},
            {"content": "저는 아침에 차를 마시는 것을 좋아합니다", "kind": "preference"},
        ],
    )
    memory_propose._process_task(ProposalTask(user_id, conversation_id, source_id, "민감한 원문 토큰"))
    with get_db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE user_id=? AND source='AI 자동 제안'",
            (user_id,),
        ).fetchone()[0]
    assert count == 1

    bad_source_id = "no-such-source"
    task = ProposalTask(user_id, conversation_id, bad_source_id, "원문을 audit에 쓰면 안 됩니다")
    monkeypatch.setattr(memory_propose, "_extract_candidates", lambda _text: (_ for _ in ()).throw(ValueError("parse failed")))
    memory_propose._process_task_safely(task)
    with get_db() as conn:
        audit_row = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action='memory.propose_failed' ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    assert audit_row is not None
    assert "원문을 audit" not in audit_row["details_json"]
    assert "parse failed" not in audit_row["details_json"]


def test_answer_saves_memory_ids_and_enqueues_only_the_user_message(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client, "proposal-input@example.com")
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setattr(memory_propose, "model_configured", lambda: True)
    captured = []
    monkeypatch.setattr(memory_propose._dispatcher, "submit", lambda task: captured.append(task) or True)
    monkeypatch.setattr(chat_routes, "search_memories", lambda *_args: [{"id": "active-id", "content": "활성 기억"}])
    monkeypatch.setattr(chat_routes, "record_memory_usage", lambda *_args: None)
    user = client.get("/api/me", headers=headers).json()
    user_message = "저는 주말에 등산하는 것을 좋아합니다."
    ctx = chat_routes.prepare_chat(ChatInput(content=user_message), user, legacy_search=False)
    result = chat_routes.save_chat_answer(
        ctx["conversation_id"],
        user,
        "답변에는 비밀 웹 결과 문구가 있습니다.",
        [{"kind": "web", "snippet": "웹 문서 비밀 결과"}],
        [],
        tool_events=[{"summary": "도구 결과 비밀 문구"}],
        memory_ids=ctx["memory_ids"],
        user_message=ctx["raw_content"],
        source_message_id=ctx["source_message_id"],
    )
    assert result["message"]["memory_ids"] == ["active-id"]
    assert len(captured) == 1
    assert captured[0].user_message == user_message
    serialized_task = json.dumps(captured[0].__dict__, ensure_ascii=False)
    assert "답변에는 비밀 웹" not in serialized_task
    assert "웹 문서 비밀" not in serialized_task
    assert "도구 결과 비밀" not in serialized_task

    fetched = client.get(f"/api/conversations/{ctx['conversation_id']}/messages", headers=headers)
    assert fetched.status_code == 200, fetched.text
    assistant = next(message for message in fetched.json() if message["role"] == "assistant")
    assert assistant["memory_ids"] == ["active-id"]
    with get_db() as conn:
        assert conn.execute(
            "SELECT memory_ids_json FROM messages WHERE id=?", (assistant["id"],)
        ).fetchone()[0] == '["active-id"]'


def test_accept_reject_isolated_csrf_guarded_and_idempotent(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "proposal-owner@example.com")
    other_client = TestClient(api.app)
    other_headers, other_id = signup(other_client, "proposal-other@example.com")
    insert_memory(owner_id, "accept-me", "평소 답변은 한국어로 간결하게 해주세요", status="proposed")
    insert_memory(owner_id, "reject-me", "주말에는 산책을 즐깁니다", status="proposed")
    indexed = []
    monkeypatch.setattr(memory_routes, "index_memory", lambda memory_id, user_id: indexed.append((memory_id, user_id)) or True)

    # Cookie-authenticated writes require the same double-submit CSRF token as other mutations.
    no_csrf = client.post("/api/memories/accept-me/accept")
    assert no_csrf.status_code == 403
    csrf_headers = {"X-CSRF-Token": client.cookies.get("morrow_csrf", "")}
    accepted = client.post("/api/memories/accept-me/accept", headers=csrf_headers)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "active"
    assert search_memories(owner_id, "한국어 간결")
    assert indexed == [("accept-me", owner_id)]
    assert client.post("/api/memories/accept-me/accept", headers=csrf_headers).status_code == 409
    assert client.post("/api/memories/reject-me/reject", headers=csrf_headers).status_code == 200
    assert client.post("/api/memories/reject-me/reject", headers=csrf_headers).status_code == 409
    assert client.get("/api/memories?status=proposed", headers=owner_headers).json() == []
    assert client.get("/api/memories?status=archived", headers=owner_headers).json()[0]["id"] == "reject-me"
    assert other_client.post("/api/memories/accept-me/accept", headers=other_headers).status_code == 404
    assert client.post("/api/memories/missing/accept", headers=csrf_headers).status_code == 404
    assert other_id != owner_id


def test_dispatcher_has_one_worker_and_bounded_pending_queue():
    first_started = threading.Event()
    release_first = threading.Event()
    second_finished = threading.Event()
    lock = threading.Lock()
    active = 0
    peak_active = 0
    processed = []

    def processor(task):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        if task.source_message_id == "first":
            first_started.set()
            assert release_first.wait(2)
        processed.append(task.source_message_id)
        if task.source_message_id == "second":
            second_finished.set()
        with lock:
            active -= 1

    dispatcher = memory_propose._ProposalDispatcher(processor, max_pending=1)
    try:
        base = dict(user_id="u", conversation_id="c", user_message="text")
        assert dispatcher.submit(ProposalTask(source_message_id="first", **base)) is True
        assert first_started.wait(1)
        assert dispatcher.submit(ProposalTask(source_message_id="second", **base)) is True
        assert dispatcher.submit(ProposalTask(source_message_id="third", **base)) is False
        release_first.set()
        assert second_finished.wait(2)
        assert processed == ["first", "second"]
        assert peak_active == 1
    finally:
        release_first.set()
        dispatcher.close(timeout=2)


def test_migration_0012_adds_persisted_memory_ids_and_idempotent_proposal_index(tmp_path, monkeypatch):
    database_path = tmp_path / "migration-0012.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    api.init_db()
    api.init_db()
    with sqlite3.connect(database_path) as conn:
        applied_versions = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations WHERE version IN (7,12) ORDER BY version"
            )
        ]
    assert applied_versions == [7, 12]
    with sqlite3.connect(database_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        assert "memory_ids_json" in columns
        assert conn.execute("SELECT memory_ids_json FROM messages").fetchall() == []
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=12").fetchall() == [(12,)]
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(memories)")}
        assert "idx_memories_auto_proposal_source_content" in indexes
