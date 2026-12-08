from __future__ import annotations

import json
import time
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.services import embeddings
from app.services import memory_propose
from app.services.memory_index import ensure_memory_vector_store
from app.services.memory_propose import ProposalTask
from app.shared import utc_now


def _client_and_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, email: str = "dedup@example.com"):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory-propose-dedup.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.delenv("EMBEDDINGS_API_KEY", raising=False)
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "on")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0.30")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_SOFT_DISTANCE", "0.32")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_TEXT_MIN", "0")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_COMPARE_MAX", "20")
    monkeypatch.setattr(config, "memory_propose_daily_max", lambda: 10)
    monkeypatch.setattr(config, "memory_propose_timeout", lambda: 20.0)
    monkeypatch.setattr(config, "embeddings_query_timeout", lambda: 3.0)
    api.init_db()
    client = TestClient(api.app)
    response = client.post(
        "/api/auth/signup",
        json={"email": email, "password": "correct-horse-42"},
    )
    assert response.status_code == 200, response.text
    user_id = str(client.get("/api/me", headers={
        "Authorization": f"Bearer {response.json()['token']}"
    }).json()["id"])
    conversation_id = f"conversation-{user_id}"
    source_message_id = f"source-{user_id}"
    with get_db() as conn:
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            (conversation_id, user_id, "합성 기억 테스트", "2026-12-08T00:00:00+00:00", "2026-12-08T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)",
            (source_message_id, conversation_id, "user", "합성 테스트 입력", "2026-12-08T00:00:00+00:00"),
        )
    return client, user_id, conversation_id, source_message_id


def _insert_memory(
    user_id: str,
    memory_id: str,
    content: str,
    *,
    status: str = "active",
    source: str = "테스트",
    created_at: str | None = None,
    updated_at: str | None = None,
) -> None:
    now = utc_now().isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,kind,status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (memory_id, user_id, content, source, created_at or now, updated_at or now, "fact", status),
        )


def _add_vector(monkeypatch: pytest.MonkeyPatch, memory_id: str, vector: list[float]) -> None:
    monkeypatch.setattr(config, "embeddings_dim", lambda: len(vector))
    with get_db() as conn:
        assert ensure_memory_vector_store(conn, create=True)
        conn.execute(
            "INSERT INTO memory_vectors(embedding,memory_id) VALUES(?,?)",
            (json.dumps(vector, separators=(",", ":")), memory_id),
        )


def _proposal_count(user_id: str) -> int:
    with get_db() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM memories WHERE user_id=? AND source='AI 자동 제안' AND status='proposed'",
            (user_id,),
        ).fetchone()[0])


def _run_candidates(
    user_id: str,
    conversation_id: str,
    source_message_id: str,
    monkeypatch: pytest.MonkeyPatch,
    candidates: list[str],
) -> None:
    monkeypatch.setattr(
        memory_propose,
        "_extract_candidates",
        lambda _text: [{"content": text, "kind": "preference"} for text in candidates],
    )
    memory_propose._process_task(
        ProposalTask(user_id, conversation_id, source_message_id, "합성 테스트 입력")
    )


def _embedder(vectors_by_text: dict[str, list[float]], calls: list[tuple[list[str], str]]):
    def embed_texts(texts: list[str], *, purpose: str):
        calls.append((list(texts), purpose))
        return [vectors_by_text[text] for text in texts]
    return embed_texts


def test_config_defaults_and_bounds(monkeypatch):
    monkeypatch.delenv("MEMORY_PROPOSE_DEDUP_DISTANCE", raising=False)
    monkeypatch.delenv("MEMORY_PROPOSE_DEDUP_SOFT_DISTANCE", raising=False)
    monkeypatch.delenv("MEMORY_PROPOSE_DEDUP_TEXT_MIN", raising=False)
    monkeypatch.delenv("MEMORY_PROPOSE_DEDUP_COMPARE_MAX", raising=False)
    assert config.memory_propose_dedup_distance() == pytest.approx(0.30)
    assert config.memory_propose_dedup_soft_distance() == pytest.approx(0.32)
    assert config.memory_propose_dedup_text_min() == pytest.approx(0.0)
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_TEXT_MIN", "0.45")
    assert config.memory_propose_dedup_text_min() == pytest.approx(0.45)
    monkeypatch.delenv("MEMORY_PROPOSE_DEDUP_TEXT_MIN")
    assert config.memory_propose_dedup_compare_max() == 20
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_SOFT_DISTANCE", "9")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_TEXT_MIN", "-1")
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_COMPARE_MAX", "500")
    assert config.memory_propose_dedup_distance() == 0
    assert config.memory_propose_dedup_soft_distance() == 2.0
    assert config.memory_propose_dedup_text_min() == 0.0
    assert config.memory_propose_dedup_compare_max() == 100
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "not-a-number")
    assert config.memory_propose_dedup_distance() == pytest.approx(0.30)


def test_active_vectors_are_user_and_status_scoped_and_audit_is_sanitized(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    other_response = client.post(
        "/api/auth/signup",
        json={"email": "other-dedup@example.com", "password": "correct-horse-42"},
    )
    assert other_response.status_code == 200, other_response.text
    other_id = str(client.get("/api/me", headers={
        "Authorization": f"Bearer {other_response.json()['token']}"
    }).json()["id"])

    _insert_memory(user_id, "owner-active", "활성 기억 원문과는 다른 문장입니다", status="active")
    _insert_memory(other_id, "other-active", "다른 사용자의 벡터만 일치하는 기억", status="active")
    _add_vector(monkeypatch, "owner-active", [1.0, 0.0, 0.0])
    _add_vector(monkeypatch, "other-active", [0.0, 1.0, 0.0])

    candidate_active = "아침에 따뜻한 음료를 즐겨 마십니다"
    candidate_other = "산책하며 동네의 골목을 둘러보는 편입니다"
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "embed_texts", _embedder({
        candidate_active: [1.0, 0.0, 0.0],
        candidate_other: [0.0, 1.0, 0.0],
    }, calls))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate_active, candidate_other])

    with get_db() as conn:
        saved = [str(row[0]) for row in conn.execute(
            "SELECT content FROM memories WHERE user_id=? AND source='AI 자동 제안' AND status='proposed'",
            (user_id,),
        ).fetchall()]
        dedup_rows = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action='memory.propose_deduped'",
            (user_id,),
        ).fetchall()
    assert saved == [candidate_other]
    assert len(calls) == 1 and calls[0][1] == "query"
    assert calls[0][0][:2] == [candidate_active, candidate_other]
    assert len(dedup_rows) == 1
    details = json.loads(dedup_rows[0]["details_json"])
    assert details == {"count": 1, "target_kinds": ["active"]}
    assert candidate_active not in dedup_rows[0]["details_json"]
    assert "owner-active" not in dedup_rows[0]["details_json"]
    assert "memory_id" not in details and "text" not in details
    client.close()


def test_pending_and_recent_archived_paraphrases_are_skipped(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    pending_text = "평일 아침에는 차를 마시는 것을 좋아합니다"
    archived_text = "주말이면 책방에 들러 책을 읽곤 합니다"
    _insert_memory(user_id, "pending-proposal", pending_text, status="proposed")
    _insert_memory(
        user_id,
        "recent-rejected-proposal",
        archived_text,
        status="archived",
        source="AI 자동 제안",
    )
    candidate_pending = "아침마다 차를 즐겨 마시는 편입니다"
    candidate_archived = "주말에 서점에서 독서를 하는 것을 선호합니다"
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(memory_propose, "ensure_memory_vector_store", lambda _conn: False)
    monkeypatch.setattr(embeddings, "embed_texts", _embedder({
        candidate_pending: [1.0, 0.0, 0.0],
        candidate_archived: [0.0, 1.0, 0.0],
        pending_text: [1.0, 0.0, 0.0],
        archived_text: [0.0, 1.0, 0.0],
    }, calls))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate_pending, candidate_archived])

    assert _proposal_count(user_id) == 0
    assert len(calls) == 1
    with get_db() as conn:
        row = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action='memory.propose_deduped'",
            (user_id,),
        ).fetchone()
    assert json.loads(row["details_json"]) == {"count": 2, "target_kinds": ["archived", "pending"]}
    client.close()


def test_pending_and_archived_comparisons_share_total_cap_and_ignore_old_archives(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    recent = utc_now().isoformat(timespec="seconds")
    old = (utc_now() - timedelta(days=45)).isoformat(timespec="seconds")
    target_texts: list[str] = []
    for index in range(13):
        text = f"대기 제안 합성 주제 번호 {index:02d}에 대한 문장입니다"
        target_texts.append(text)
        _insert_memory(user_id, f"pending-{index}", text, status="proposed")
    for index in range(13):
        text = f"최근 거절 합성 주제 번호 {index:02d}에 대한 문장입니다"
        target_texts.append(text)
        _insert_memory(
            user_id,
            f"archived-{index}",
            text,
            status="archived",
            source="AI 자동 제안",
            created_at=old,
            updated_at=recent,
        )
    old_text = "오래전에 거절된 제안은 비교 대상이 되지 않는 합성 문장입니다"
    _insert_memory(
        user_id,
        "archived-old",
        old_text,
        status="archived",
        source="AI 자동 제안",
        created_at=old,
        updated_at=old,
    )
    candidate = "전혀 다른 내용을 담은 독립적인 합성 후보입니다"
    vectors = {text: [0.0, 1.0, 0.0] for text in target_texts}
    vectors[candidate] = [1.0, 0.0, 0.0]
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(memory_propose, "ensure_memory_vector_store", lambda _conn: False)
    monkeypatch.setattr(embeddings, "embed_texts", _embedder(vectors, calls))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate])

    assert calls[0][0][0] == candidate
    assert len(calls[0][0]) == 21  # one candidate plus the shared 20-target cap
    assert old_text not in calls[0][0]
    assert sum("대기 제안" in text for text in calls[0][0]) == 13
    assert sum("최근 거절" in text for text in calls[0][0]) == 7
    assert _proposal_count(user_id) == 1
    client.close()


def test_embedding_failure_falls_back_to_string_dedup(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    exact_duplicate = "저는 평소 짧고 명확한 답변을 선호합니다"
    new_candidate = "주말에는 동네 산책을 즐기는 편입니다"
    _insert_memory(user_id, "existing-string", exact_duplicate, status="active")
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "embed_texts", lambda texts, *, purpose: calls.append((list(texts), purpose)) or None)
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [exact_duplicate, new_candidate])

    assert len(calls) == 1
    assert calls[0] == ([new_candidate], "query")
    with get_db() as conn:
        saved = [str(row[0]) for row in conn.execute(
            "SELECT content FROM memories WHERE user_id=? AND source='AI 자동 제안' AND status='proposed'",
            (user_id,),
        ).fetchall()]
    assert saved == [new_candidate]
    client.close()


def test_embedding_failure_runs_legacy_string_search_fallback(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    candidate = "이번 주말 산책 코스를 알아보는 것을 좋아합니다"
    legacy_match = "동네 산책 코스를 자주 찾아보는 것을 좋아합니다"
    search_calls = []
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "circuit_state", lambda: "closed")
    monkeypatch.setattr(embeddings, "embed_texts", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        memory_propose,
        "search_memories",
        lambda user, query, top_k: search_calls.append((user, query, top_k))
        or [{"content": legacy_match}],
    )
    monkeypatch.setattr(
        memory_propose,
        "_similar",
        lambda left, right: left == candidate and right == legacy_match,
    )
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate])

    assert search_calls == [(user_id, candidate, 5)]
    assert _proposal_count(user_id) == 0
    client.close()


def test_zero_distance_keeps_existing_search_and_makes_no_new_embedding_call(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    candidate = "기존 검색 결과와 문장 유사도로 제외되는 후보입니다"
    monkeypatch.setenv("MEMORY_PROPOSE_DEDUP_DISTANCE", "0")
    search_calls = []
    embed_calls = []
    monkeypatch.setattr(memory_propose, "search_memories", lambda *_args, **_kwargs: search_calls.append(True) or [{"content": candidate}])
    monkeypatch.setattr(embeddings, "embed_texts", lambda *_args, **_kwargs: embed_calls.append(True))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate])

    assert search_calls == [True]
    assert embed_calls == []
    assert _proposal_count(user_id) == 0
    client.close()


def test_embedding_is_skipped_when_proposal_deadline_has_no_remaining_budget(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    candidate = "제한 시간이 지나도 기존 동작으로 저장할 합성 후보입니다"
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(config, "memory_propose_timeout", lambda: 0.01)
    monkeypatch.setattr(config, "embeddings_query_timeout", lambda: 0.1)
    monkeypatch.setattr(memory_propose, "_extract_candidates", lambda _text: (time.sleep(0.02) or [{"content": candidate, "kind": "fact"}]))
    embed_calls = []
    monkeypatch.setattr(embeddings, "embed_texts", lambda *_args, **_kwargs: embed_calls.append(True))
    memory_propose._process_task(ProposalTask(user_id, conversation_id, source_id, "합성 테스트 입력"))

    assert embed_calls == []
    assert _proposal_count(user_id) == 1
    client.close()


def test_auto_propose_off_calls_neither_model_nor_embeddings(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    monkeypatch.setenv("MEMORY_AUTO_PROPOSE", "off")
    model_calls = []
    embedding_calls = []
    monkeypatch.setattr(memory_propose, "_extract_candidates", lambda *_args, **_kwargs: model_calls.append(True))
    monkeypatch.setattr(embeddings, "embed_texts", lambda *_args, **_kwargs: embedding_calls.append(True))
    memory_propose._process_task(ProposalTask(user_id, conversation_id, source_id, "합성 테스트 입력"))

    assert model_calls == []
    assert embedding_calls == []
    client.close()


def test_open_embedding_circuit_skips_provider_request_and_fails_open(tmp_path, monkeypatch):
    client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    candidate = "회로가 열린 상태에서도 보존되는 합성 후보입니다"
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "circuit_state", lambda: "open")
    embed_calls = []
    monkeypatch.setattr(embeddings, "embed_texts", lambda *_args, **_kwargs: embed_calls.append(True))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, [candidate])

    assert embed_calls == []
    assert _proposal_count(user_id) == 1
    client.close()


def test_probe_has_thirty_synthetic_pairs_and_skips_without_embedding_env(monkeypatch, capsys):
    from scripts import memory_dedup_probe

    pairs = memory_dedup_probe._load_pairs()
    assert sum(pair["label"] == "duplicate" for pair in pairs) >= 30
    assert sum(pair["label"] == "non_duplicate" for pair in pairs) >= 30
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    assert memory_dedup_probe.main() == 0
    assert "건너뜀" in capsys.readouterr().out


def test_active_vector_distance_is_scoped_before_evaluation_with_many_other_user_vectors(tmp_path, monkeypatch):
    from contextlib import contextmanager

    client, user_id, _conversation_id, _source_id = _client_and_user(tmp_path, monkeypatch)
    other_response = client.post(
        "/api/auth/signup",
        json={"email": "many-vectors@example.com", "password": "correct-horse-42"},
    )
    assert other_response.status_code == 200, other_response.text
    other_id = str(client.get("/api/me", headers={
        "Authorization": f"Bearer {other_response.json()['token']}"
    }).json()["id"])

    _insert_memory(user_id, "owner-active-bounded", "소유자 활성 기억", status="active")
    _add_vector(monkeypatch, "owner-active-bounded", [1.0, 0.0, 0.0])
    now = utc_now().isoformat(timespec="seconds")
    with get_db() as conn:
        assert ensure_memory_vector_store(conn)
        for index in range(128):
            memory_id = f"foreign-active-{index}"
            conn.execute(
                "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,kind,status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (memory_id, other_id, f"다른 사용자 합성 기억 {index}", "테스트", now, now, "fact", "active"),
            )
            conn.execute(
                "INSERT INTO memory_vectors(embedding,memory_id) VALUES(?,?)",
                (json.dumps([0.0, 1.0, 0.0]), memory_id),
            )

    candidate = "아침에는 따뜻한 음료를 즐깁니다"
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "circuit_state", lambda: "closed")
    monkeypatch.setattr(embeddings, "embed_texts", lambda _texts, *, purpose: [[1.0, 0.0, 0.0]])
    distance_evaluations = []
    real_get_db = get_db
    real_ensure_vector_store = ensure_memory_vector_store

    @contextmanager
    def instrumented_get_db():
        with real_get_db() as conn:
            assert real_ensure_vector_store(conn)
            conn.create_function(
                "vec_distance_cosine",
                2,
                lambda _stored, _query: distance_evaluations.append(True) or 0.0,
            )
            yield conn

    monkeypatch.setattr(memory_propose, "get_db", instrumented_get_db)
    monkeypatch.setattr(memory_propose, "ensure_memory_vector_store", lambda _conn: True)
    matches = memory_propose._semantic_duplicate_targets(
        user_id,
        [candidate],
        [],
        threshold=0.30,
        soft_threshold=0.32,
        text_min=0.45,
        deadline=time.monotonic() + 20,
    )

    assert matches == {0: {"active"}}
    assert len(distance_evaluations) == 1
    client.close()


def test_normalized_character_bigram_dice_strips_spacing_punctuation_and_boilerplate():
    import unicodedata

    left = "사용자는 디카페인 오트 라떼를 좋아합니다."
    right = "디카페인 오트라떼 좋아함!"
    assert memory_propose._normalize_dedup_text(left) == memory_propose._normalize_dedup_text(right)
    assert memory_propose._dedup_text_similarity(left, right) == pytest.approx(1.0)
    decomposed = unicodedata.normalize("NFD", right)
    assert memory_propose._normalize_dedup_text(decomposed) == memory_propose._normalize_dedup_text(right)


def test_semantic_duplicate_uses_hard_or_soft_distance_and_text_signal():
    similar_left = "아침에 디카페인 오트라떼를 마심"
    similar_right = "아침엔 디카페인 오트 라떼만 마심"
    unrelated = "주말에는 도자기 접시를 만들고 정리합니다"
    options = {"hard_threshold": 0.18, "soft_threshold": 0.32, "text_min": 0.45}

    assert memory_propose._is_semantic_duplicate(0.10, similar_left, unrelated, **options)
    assert memory_propose._is_semantic_duplicate(0.25, similar_left, similar_right, **options)
    assert not memory_propose._is_semantic_duplicate(0.25, similar_left, unrelated, **options)
    assert not memory_propose._is_semantic_duplicate(0.40, similar_left, similar_right, **options)


def test_distance_is_inclusive_and_text_similarity_gate_is_opt_in():
    similar_left = "아침에 디카페인 오트라떼를 마심"
    similar_right = "아침엔 디카페인 오트 라떼만 마심"
    options = {"hard_threshold": 0.30, "soft_threshold": 0.32}

    assert memory_propose._is_semantic_duplicate(
        0.30, similar_left, similar_right, text_min=0.0, **options
    )
    assert not memory_propose._is_semantic_duplicate(
        0.31, similar_left, similar_right, text_min=0.0, **options
    )
    assert memory_propose._is_semantic_duplicate(
        0.31, similar_left, similar_right, text_min=0.45, **options
    )


def test_paraphrases_below_default_distance_are_filtered_and_distinct_proposal_survives(tmp_path, monkeypatch):
    _client, user_id, conversation_id, source_id = _client_and_user(tmp_path, monkeypatch)
    targets = [
        "아침에 디카페인 오트라떼를 마심",
        "평일 아침에 간단한 메모를 선호함",
        "한국어로 짧은 답변을 선호함",
        "주말에는 도자기 접시를 만드는 편",
    ]
    candidates = [
        "아침엔 디카페인 오트 라떼만 마심",
        "평일 아침에는 간단한 메모를 선호함",
        "한국어의 짧은 답변을 선호함",
        "아침마다 허브 화분에 물을 줌",
    ]
    for index, target in enumerate(targets):
        _insert_memory(
            user_id,
            f"paraphrase-target-{index}",
            target,
            status="proposed",
            source="AI 자동 제안",
        )

    def vector_at_distance(distance: float) -> list[float]:
        cosine = 1.0 - distance
        return [cosine, (1.0 - cosine * cosine) ** 0.5]

    vectors = {target: [1.0, 0.0] for target in targets}
    vectors.update({
        candidates[0]: vector_at_distance(0.108),
        candidates[1]: vector_at_distance(0.22),
        candidates[2]: vector_at_distance(0.26),
        candidates[3]: vector_at_distance(0.382),
    })
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embeddings.invalid/v1")
    monkeypatch.setattr(embeddings, "circuit_state", lambda: "closed")
    monkeypatch.setattr(embeddings, "embed_texts", _embedder(vectors, []))
    _run_candidates(user_id, conversation_id, source_id, monkeypatch, candidates)

    with get_db() as conn:
        saved = [str(row[0]) for row in conn.execute(
            "SELECT content FROM memories WHERE user_id=? AND source='AI 자동 제안' "
            "AND status='proposed' AND id NOT LIKE 'paraphrase-target-%' ORDER BY content",
            (user_id,),
        ).fetchall()]
    assert saved == [candidates[3]]
    assert _proposal_count(user_id) == 5


def test_probe_prints_distance_grid_with_mocked_embeddings(monkeypatch, capsys):
    from scripts import memory_dedup_probe

    monkeypatch.setattr(config, "embeddings_api_base", lambda: "https://embeddings.invalid/v1")
    monkeypatch.setattr(config, "memory_propose_dedup_distance", lambda: 0.30)
    monkeypatch.setattr(config, "memory_propose_dedup_text_min", lambda: 0.0)

    def vector_at_distance(distance: float) -> list[float]:
        cosine = 1.0 - distance
        return [cosine, (1.0 - cosine * cosine) ** 0.5]

    def mock_embed_texts(texts: list[str], *, purpose: str):
        assert purpose == "query"
        pairs = memory_dedup_probe._load_pairs()
        vectors = []
        for pair in pairs:
            vectors.extend(([1.0, 0.0], vector_at_distance(0.20 if pair["label"] == "duplicate" else 0.50)))
        assert len(vectors) == len(texts)
        return vectors

    monkeypatch.setattr(memory_dedup_probe, "embed_texts", mock_embed_texts)
    assert memory_dedup_probe.main() == 0
    output = capsys.readouterr().out
    assert "순수 거리 임계값 표" in output
    assert "| 0.18 | 0/30 | 0/30 |" in output
    assert "| 0.30 | 30/30 | 0/30 |" in output
    assert "| 0.38 | 30/30 | 0/30 |" in output
    assert "텍스트 유사도 보조: 꺼짐" in output
