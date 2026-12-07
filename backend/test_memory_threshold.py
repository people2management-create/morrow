from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from app import config
from app.database import get_db
from app.services import embeddings, memory_index
from app.services.memory_search import _fts_query, search_memories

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
RELATED_QUERIES = [
    ("내 차 연식 알려줘", "active-car"),
    ("좋아하는 커피가 뭐야?", "active-coffee"),
    ("교토에서 선호하는 숙소가 뭐야?", "active-kyoto"),
    ("반려묘 이름이 뭐야?", "active-cat"),
    ("업무 보고서 작성 방식은?", "active-style"),
]


@pytest.fixture(autouse=True)
def reset_embedding_circuit_breaker(monkeypatch):
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker())


def require_sqlite_vec() -> None:
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")


def test_memory_vector_distance_config_is_bounded_and_independent_of_rag(monkeypatch):
    monkeypatch.delenv("MEMORY_VECTOR_MAX_DISTANCE", raising=False)
    monkeypatch.delenv("RAG_VECTOR_MAX_DISTANCE", raising=False)
    assert config.memory_vector_max_distance() == 0.9
    assert config.rag_vector_max_distance() == 1.0

    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "0.3")
    assert config.memory_vector_max_distance() == 0.3
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "2.0")
    assert config.memory_vector_max_distance() == 2.0
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "0.1")
    assert config.memory_vector_max_distance() == 0.3
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "3.0")
    assert config.memory_vector_max_distance() == 2.0
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "off")
    assert config.memory_vector_max_distance() is None
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "none")
    assert config.memory_vector_max_distance() is None
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "invalid")
    assert config.memory_vector_max_distance() == 0.9


def test_closed_korean_stopwords_and_content_words():
    stopword_query = (
        "그리고 그런데 그러나 하지만 그래서 그럼 이것 그것 저것 이거 그거 저거 "
        "이게 그게 이건 그건 저건 나는 나도 나만 내가 제가 저는 저도 제는 "
        "걸 뭔가 어때 어떄 어디 언제 누가"
    )
    assert _fts_query(stopword_query) == ""

    content_words = "나이 아이 이사 가구 도서 거리 제주 내일 그림 이름 저녁 어제"
    assert _fts_query(content_words) == " OR ".join(
        f'"{word}"*' for word in content_words.split()
    )
    # Stopwords are exact tokens; do not strip general particle suffixes.
    assert _fts_query("나이는") == '"나이는"*'
    assert _fts_query("제도") == '"제도"*'


def _category(text: str) -> int:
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
    return 6


def _fake_vector(text: str) -> list[float]:
    vector = [0.0] * 7
    is_seed = any(text == content for _, content in ACTIVE_SEEDS)
    category = _category(text)
    # Relevant targets land at 0.7 L2 distance; unrelated short memories at 0.95.
    magnitude = 0.3 if is_seed and category < 6 else 0.05 if is_seed else 1.0
    vector[category] = magnitude
    return vector


def _prepare_vector_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    require_sqlite_vec()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory-threshold.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 7)
    monkeypatch.delenv("RAG_VECTOR_MAX_DISTANCE", raising=False)
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "0.9")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-memory-embeddings.test/v1")

    import main as api

    api.init_db()
    user_id = "i1-synthetic-user"
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (user_id, "i1-synthetic@example.test", "synthetic-test-hash", "2026-12-07"),
        )
        for memory_id, content in ACTIVE_SEEDS:
            conn.execute(
                "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
                "VALUES(?,?,?,?,?,?,?)",
                (memory_id, user_id, content, "합성 회귀 시드", "2026-12-07", "2026-12-07", "active"),
            )
        conn.executemany(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
            "VALUES(?,?,?,?,?,?,?)",
            [
                ("proposed-car", user_id, "차 연식은 2025년식 모델이다", "합성", "2026-12-07", "2026-12-07", "proposed"),
                ("archived-birthday", user_id, "내 생일은 1988년 1월 1일이다", "합성", "2026-12-07", "2026-12-07", "archived"),
            ],
        )

    def fake_post(url, *, headers, json, timeout):
        vectors = [_fake_vector(str(text)) for text in json["input"]]
        payload = {
            "data": [
                {"index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    for memory_id, _ in ACTIVE_SEEDS:
        assert memory_index.index_memory(memory_id, user_id)
    return user_id


def test_memory_threshold_filters_irrelevant_short_memories_and_preserves_related_hits(
    tmp_path, monkeypatch
):
    user_id = _prepare_vector_fixture(tmp_path, monkeypatch)

    assert search_memories(user_id, "오늘 날씨 어때", top_k=5) == []
    assert search_memories(user_id, "나는 어디서 무엇을 했지?", top_k=5) == []
    assert search_memories(user_id, "김치찌개 끓이는 법", top_k=5) == []

    car_hit = search_memories(user_id, "내 차 연식", top_k=5)
    assert [row["id"] for row in car_hit] == ["active-car"]
    assert 0.6 <= car_hit[0]["vector_distance"] <= 0.8
    for query, expected_id in RELATED_QUERIES:
        hits = search_memories(user_id, query, top_k=5)
        hit = next((row for row in hits if row["id"] == expected_id), None)
        assert hit is not None, (query, hits)
        assert 0.6 <= hit["vector_distance"] <= 0.8

    # The explicit opt-outs preserve the previous, looser vector behavior.
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "off")
    assert search_memories(user_id, "오늘 날씨 어때", top_k=5)
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "1.0")
    assert search_memories(user_id, "오늘 날씨 어때", top_k=5)

    # Non-active memories remain excluded even when the vector ceiling is disabled.
    with get_db() as conn:
        assert memory_index.ensure_memory_vector_store(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_vectors WHERE memory_id IN (?,?)",
            ("proposed-car", "archived-birthday"),
        ).fetchone()[0] == 0
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "off")
    assert "proposed-car" not in [row["id"] for row in search_memories(user_id, "차 연식", top_k=20)]
    assert "archived-birthday" not in [row["id"] for row in search_memories(user_id, "생일", top_k=20)]
