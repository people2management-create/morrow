import sqlite3

from app import config, database
from app.services.context_budget import choose_context, estimate_tokens
from app.services.conversation_summary import compact_conversation, generate_summary


def test_budget_keeps_latest_question_and_stays_within_limit(monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_MAX_TOKENS", 0, raising=False)
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i} " + "내용 " * 20} for i in range(200)]
    summary = "이전 대화의 핵심은 합성된 내용입니다."
    result = choose_context(history, budget=90, summary=summary)
    assert result[-1] == history[-1]
    assert sum(estimate_tokens(item["content"]) + 4 for item in result) <= 90
    assert result[0]["role"] == "system"


def test_summary_failure_falls_back_to_recent_messages():
    history = [{"role": "user", "content": f"turn-{i}"} for i in range(20)]
    result = choose_context(history, budget=20, summarize=lambda _: None)
    assert result[-1] == history[-1]
    assert all(item["role"] != "system" for item in result)


def test_summary_prompt_wraps_conversation_as_untrusted(monkeypatch):
    captured = {}
    def fake_model(messages):
        captured["messages"] = messages
        return "요약"
    monkeypatch.setattr("app.services.conversation_summary.call_model", fake_model)
    assert generate_summary([{"role": "user", "content": "합성 질문"}]) == "요약"
    assert "<untrusted" in captured["messages"][1]["content"]
    assert "합성 질문" in captured["messages"][1]["content"]


def test_compact_is_user_scoped_and_cascades_on_delete(tmp_path, monkeypatch):
    db_path = tmp_path / "context.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    database.init_db()
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES('u','u@example.test','x','now')")
        conn.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES('c','u','t','now','now')")
        conn.execute("INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES('m','c','user','합성 메시지','now')")
    monkeypatch.setattr("app.services.conversation_summary.generate_summary", lambda messages, generator=None: "합성 요약")
    assert compact_conversation("c", "other")["status"] == "not_found"
    result = compact_conversation("c", "u")
    assert result["status"] == "compacted"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT count(*) FROM conversation_summaries").fetchone() == (1,)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM conversations WHERE id='c'")
        assert conn.execute("SELECT count(*) FROM conversation_summaries").fetchone() == (0,)
