from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import chat as chat_routes
from app.services import embeddings, memory_index
from app.services.memory_search import recent_active_memories, search_memories, _fts_query
from app.shared import ChatInput


ACTIVE_SEEDS = [
    ("active-car", "차 연식은 2022년식 아이오닉 5다"),
    ("active-birthday", "내 생일이 1990년 5월 12일이다"),
    ("active-kyoto", "내가 교토에서 묵을 숙소는 조용한 곳을 선호한다"),
    ("active-coffee", "내가 좋아하는 커피는 아이스 아메리카노다"),
    ("active-cat", "반려묘 이름은 나비다"),
    ("active-style", "업무 보고서는 간결한 한국어로 작성한다"),
    ("active-vehicle", "차량 보험은 7월에 갱신한다"),
    ("active-hiking", "주말에는 산책을 즐긴다"),
    ("active-tea", "아침에는 녹차를 마신다"),
    ("active-meeting", "회의는 오후가 편하다"),
    ("active-travel", "짐은 가볍게 챙긴다"),
    ("active-dining", "식당은 예약이 가능한 곳을 선호한다"),
    ("active-files", "문서는 날짜순으로 정리한다"),
    ("active-language", "업무 대화는 한국어로 한다"),
    ("active-fitness", "주 3회 수영한다"),
    ("active-weekend", "주말에는 사진을 찍는다"),
]


@pytest.fixture(autouse=True)
def reset_embedding_circuit_breaker(monkeypatch):
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())


def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory-precision.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.delenv("EMBEDDINGS_API_KEY", raising=False)
    monkeypatch.delenv("MEMORY_FALLBACK_RECENT", raising=False)
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def seed_memories(user_id: str) -> None:
    with get_db() as conn:
        for memory_id, content in ACTIVE_SEEDS:
            conn.execute(
                "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
                "VALUES(?,?,?,?,?,?,?)",
                (memory_id, user_id, content, "G2-0 회귀 시드", "2026-12-07", "2026-12-07", "active"),
            )
        conn.executemany(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
            "VALUES(?,?,?,?,?,?,?)",
            [
                ("proposed-car", user_id, "차 연식은 2025년식 모델이다", "G2-0 회귀 시드", "2026-12-07", "2026-12-07", "proposed"),
                ("archived-birthday", user_id, "내 생일은 1988년 1월 1일이다", "G2-0 회귀 시드", "2026-12-07", "2026-12-07", "archived"),
                ("proposed-kyoto", user_id, "내가 교토에서 묵을 숙소는 역 근처다", "G2-0 회귀 시드", "2026-12-07", "2026-12-07", "proposed"),
                ("archived-coffee", user_id, "내가 좋아하는 커피는 라테다", "G2-0 회귀 시드", "2026-12-07", "2026-12-07", "archived"),
            ],
        )


def require_sqlite_vec() -> None:
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")


def setup_fake_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "embeddings_dim", lambda: 32)
    monkeypatch.setattr(config, "rag_vector_max_distance", lambda: 1.0)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-memory-embeddings.test/v1")

    def category(text: str) -> int:
        if "내 차" in text and "연식" not in text:
            return 30
        if "차 연식" in text or "아이오닉" in text:
            return 0
        if "생일" in text:
            return 1
        if "교토" in text:
            return 2
        if "커피" in text or "아메리카노" in text:
            return 3
        if "반려묘" in text or "나비" in text:
            return 4
        if "업무 보고서" in text or "간결한 한국어" in text:
            return 5
        if "김치찌개" in text:
            return 31
        return 6

    def fake_post(url, *, headers, json, timeout):
        vectors = []
        for text in json["input"]:
            vector = [0.0] * 32
            vector[category(str(text))] = 1.0
            vectors.append(vector)
        payload = {
            "data": [
                {"index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)


def create_seeded_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, str]:
    client = make_client(tmp_path, monkeypatch)
    response = client.post(
        "/api/auth/signup",
        json={"email": "g2-0-precision@example.com", "password": "correct-horse-42"},
    )
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    user_response = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert user_response.status_code == 200, user_response.text
    user_id = str(user_response.json()["id"])
    seed_memories(user_id)
    return client, user_id


def test_memory_fallback_defaults_to_zero_and_zero_limit_returns_empty(tmp_path, monkeypatch):
    _, user_id = create_seeded_user(tmp_path, monkeypatch)
    assert config.memory_fallback_recent() == 0
    assert recent_active_memories(user_id, limit=0) == []
    assert recent_active_memories(user_id) == []

    monkeypatch.setenv("MEMORY_FALLBACK_RECENT", "101")
    assert config.memory_fallback_recent() == 100
    monkeypatch.setenv("MEMORY_FALLBACK_RECENT", "-1")
    assert config.memory_fallback_recent() == 0

    monkeypatch.setenv("MEMORY_FALLBACK_RECENT", "3")
    assert config.memory_fallback_recent() == 3
    assert len(recent_active_memories(user_id)) == 3


def test_fts_query_drops_korean_stopwords_and_keeps_single_character_exact():
    assert _fts_query("내 차 연식 알려줘") == '"차" OR "연식"*'
    assert _fts_query("내가 무엇을 알려줘") == ""
    assert _fts_query("차") == '"차"'
    assert _fts_query("그리고 나는 이것 어때") == ""
    assert _fts_query("나이 아이 이사 가구 도서 거리 제주 내일 그림 이름 저녁 어제") == (
        '"나이"* OR "아이"* OR "이사"* OR "가구"* OR "도서"* OR "거리"* OR '
        '"제주"* OR "내일"* OR "그림"* OR "이름"* OR "저녁"* OR "어제"*'
    )


@pytest.mark.parametrize("use_vectors", [False, True], ids=["fts-only", "fake-vectors"])
def test_g2_0_korean_precision_golden_seed(tmp_path, monkeypatch, use_vectors):
    if use_vectors:
        require_sqlite_vec()
    client, user_id = create_seeded_user(tmp_path, monkeypatch)
    if use_vectors:
        setup_fake_embeddings(monkeypatch)
        for memory_id, _ in ACTIVE_SEEDS:
            assert memory_index.index_memory(memory_id, user_id)

    def ids(query: str) -> list[str]:
        return [str(row["id"]) for row in search_memories(user_id, query, top_k=5)]

    assert ids("내 차 연식 알려줘") == ["active-car"]
    assert ids("내 생일이 언제야") == ["active-birthday"]
    assert ids("김치찌개 끓이는 법") == []

    # One-character "차" must not prefix-match the unrelated token "차량".
    assert ids("내 차") == ["active-car"]

    related_queries = [
        ("내 차 연식 알려줘", "active-car"),
        ("좋아하는 커피가 뭐야?", "active-coffee"),
        ("교토에서 선호하는 숙소가 뭐야?", "active-kyoto"),
        ("반려묘 이름이 뭐야?", "active-cat"),
        ("업무 보고서 작성 방식은?", "active-style"),
    ]
    assert sum(expected in ids(query) for query, expected in related_queries) == 5
    for query, expected in related_queries:
        assert expected in ids(query)

    ctx = chat_routes.prepare_chat(
        ChatInput(content="김치찌개 끓이는 법"),
        {"id": user_id, "memory_enabled": True},
        legacy_search=False,
    )
    assert ctx["memory_ids"] == []
    assert ctx["memory_context"] == ""
    assert "proposed-car" not in ids("내 차 연식 알려줘")
    assert "archived-birthday" not in ids("내 생일이 언제야")
