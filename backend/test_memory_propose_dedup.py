from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import config
from app.database import get_db
from app.services import memory_propose
from test_memory_propose import create_source_turn, insert_memory, make_client, signup


def test_semantic_duplicate_matches_pending_and_archived_without_text_in_audit(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "dedup@example.com")
    insert_memory(user_id, "pending", "아침에는 디카페인 오트라떼만 마심", status="proposed")
    insert_memory(user_id, "rejected", "저녁에는 매운 음식을 피한다", status="archived")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0.25")
    vectors = {
        "아침에는 디카페인 오트라떼만 마심": [1.0, 0.0],
        "아침마다 카페인 없는 오트 라테를 마셔": [1.1, 0.0],
        "저녁에는 매운 음식을 피한다": [0.0, 1.0],
        "밤에는 매운 요리를 먹지 않는다": [0.1, 1.0],
        "전혀 다른 후보": [1.0, 1.0],
    }
    monkeypatch.setattr(
        memory_propose,
        "embed_texts",
        lambda texts, *, purpose: [vectors[text] for text in texts],
    )
    assert memory_propose._semantic_duplicate(user_id, "아침마다 카페인 없는 오트 라테를 마셔") == (True, {"proposed": 1})
    assert memory_propose._semantic_duplicate(user_id, "밤에는 매운 요리를 먹지 않는다") == (True, {"archived": 1})
    assert memory_propose._semantic_duplicate(user_id, "전혀 다른 후보") == (False, {})

    with get_db() as conn:
        audit = memory_propose._audit_dedup(user_id, {"proposed": 1})
        row = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action='memory.propose_deduped'",
            (user_id,),
        ).fetchone()
    assert row is not None
    assert json.loads(row["details_json"]) == {"counts": {"proposed": 1}}
    assert "오트" not in row["details_json"]
    assert "pending" not in row["details_json"]


def test_semantic_duplicate_compare_cap_and_fail_open(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "dedup-cap@example.com")
    for index in range(5):
        insert_memory(user_id, f"pending-{index}", f"대기 중인 합성 기억 {index}", status="proposed")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0.25")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_COMPARE_MAX", "2")
    calls: list[list[str]] = []

    def failing_embed(texts, *, purpose):
        calls.append(list(texts))
        if len(calls) == 1:
            return [[0.0, 0.0]]
        raise TimeoutError("synthetic embedding timeout")

    monkeypatch.setattr(memory_propose, "embed_texts", failing_embed)
    assert memory_propose._semantic_duplicate(user_id, "새 후보") == (False, {})
    assert len(calls) == 2
    assert len(calls[1]) == 2


def test_dedup_distance_zero_preserves_existing_behavior(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "dedup-off@example.com")
    insert_memory(user_id, "pending", "의미가 같은 기존 기억", status="proposed")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0")
    called = []
    monkeypatch.setattr(memory_propose, "embed_texts", lambda *args, **kwargs: called.append(True))
    assert memory_propose._semantic_duplicate(user_id, "완전히 다른 표현") == (False, {})
    assert called == []
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "bad")
    assert config.memory_propose_dedup_distance() == 0.25


def test_process_semantic_duplicate_is_excluded_and_audited(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    _, user_id = signup(client, "dedup-process@example.com")
    conversation_id, source_id = "dedup-conversation", "dedup-source"
    create_source_turn(user_id, conversation_id, source_id)
    insert_memory(user_id, "existing-proposal", "아침에는 디카페인 오트라떼만 마심", status="proposed")
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setattr(config, "memory_propose_daily_max", lambda: 10)
    monkeypatch.setattr(memory_propose, "_extract_candidates", lambda _: [{"content": "아침마다 카페인 없는 오트 라테를 마셔", "kind": "preference"}])
    monkeypatch.setattr(memory_propose, "search_memories", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(memory_propose, "embed_texts", lambda texts, *, purpose: [[1.0, 0.0] for _ in texts])
    memory_propose._process_task(memory_propose.ProposalTask(user_id, conversation_id, source_id, "합성 원문"))
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE user_id=? AND status='proposed'", (user_id,)).fetchone()[0] == 1
        row = conn.execute("SELECT details_json FROM audit_log WHERE user_id=? AND action='memory.propose_deduped'", (user_id,)).fetchone()
    assert row is not None
    assert "아침" not in row["details_json"]
