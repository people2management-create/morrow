from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from app import config
from app.database import get_db
from app.services import embeddings, memory_index
from app.services.memory_search import (
    _fts_query,
    _memory_vector_distance_allowed,
    search_memories,
)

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
BOUNDARY_SEEDS = [
    ("active-car", "차는 2022년식 아이오닉 5다"),
    ("active-birthday", "내 생일이 1990년 5월 12일이다"),
    ("active-kyoto", "내가 교토에서 묵을 숙소는 조용한 곳을 선호한다"),
    ("active-coffee", "내가 좋아하는 커피는 아이스 아메리카노다"),
    ("active-cat", "반려묘 이름은 나비다"),
    ("active-style", "업무 보고서는 간결한 한국어로 작성한다"),
    ("active-vehicle", "차량 보험은 7월에 갱신한다"),
]
BOUNDARY_RELATED_QUERIES = [
    ("내 차 연식이 어떻게 돼?", "active-car"),
    ("내 생일이 언제야", "active-birthday"),
    ("교토에서 선호하는 숙소가 뭐야?", "active-kyoto"),
    ("좋아하는 커피가 뭐야?", "active-coffee"),
    ("반려묘 이름이 뭐야?", "active-cat"),
    ("업무 보고서 작성 방식은?", "active-style"),
    ("내 차량 보험 언제 갱신?", "active-vehicle"),
]
BOUNDARY_UNRELATED_QUERIES = [
    "오늘 날씨 어때",
    "나는 어디서 무엇을 했지?",
    "김치찌개 끓이는 법",
    "오늘 서울 미세먼지 어때?",
    "비트코인 가격 알려줘",
    "이번 주 영화 추천해 줘",
    "프랑스어로 인사하는 법",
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


def test_memory_vector_agree_distance_is_bounded_and_fails_open(monkeypatch):
    monkeypatch.delenv("MEMORY_VECTOR_MAX_DISTANCE", raising=False)
    monkeypatch.delenv("MEMORY_VECTOR_AGREE_DISTANCE", raising=False)
    assert config.memory_vector_agree_distance() == 0.95

    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "1.0")
    assert config.memory_vector_agree_distance() == 1.0
    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "1.2")
    assert config.memory_vector_agree_distance() == 1.2

    for invalid in ("0.99", "1.201", "nan", "invalid", "off", "none", ""):
        monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", invalid)
        assert config.memory_vector_agree_distance() is None, invalid

    monkeypatch.delenv("MEMORY_VECTOR_AGREE_DISTANCE", raising=False)
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "1.3")
    assert config.memory_vector_agree_distance() is None


@pytest.mark.parametrize(
    ("distance", "fts_hit", "expected"),
    [
        (0.903, True, True),
        (0.903, False, False),
        (0.93, False, False),
        (0.99, False, False),
        (0.96, True, False),
        (0.89, False, True),
    ],
)
def test_memory_vector_agreement_applies_only_to_the_bounded_same_memory_case(
    distance, fts_hit, expected
):
    assert _memory_vector_distance_allowed(distance, 0.9, 0.95, fts_hit) is expected
    assert _memory_vector_distance_allowed(distance, 0.9, None, fts_hit) is (
        distance <= 0.9
    )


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


def _prepare_boundary_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    require_sqlite_vec()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "memory-boundary.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 14)
    monkeypatch.setenv("MEMORY_VECTOR_MAX_DISTANCE", "0.9")
    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "0.95")
    monkeypatch.setenv("MEMORY_VECTOR_SURE_DISTANCE", "0.85")
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-memory-embeddings.test/v1")

    import main as api

    api.init_db()
    user_id = "i1-boundary-user"
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (user_id, "i1-boundary@example.com", "synthetic-test-hash", "2026-12-08"),
        )
        for memory_id, content in BOUNDARY_SEEDS:
            conn.execute(
                "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
                "VALUES(?,?,?,?,?,?,?)",
                (memory_id, user_id, content, "합성 경계 회귀", "2026-12-08", "2026-12-08", "active"),
            )

    target_ids = {content: index for index, (_, content) in enumerate(BOUNDARY_SEEDS)}
    query_ids = {
        query: index for index, (query, _) in enumerate(BOUNDARY_RELATED_QUERIES)
    }
    query_ids.update({query: 7 + index for index, query in enumerate(BOUNDARY_UNRELATED_QUERIES)})
    query_ids["내 사륜차 알려줘"] = 0

    def fake_post(url, *, headers, json, timeout):
        vectors = []
        for text in json["input"]:
            vector = [0.0] * 14
            if str(text) in target_ids:
                index = target_ids[str(text)]
                distance = 0.903 if index == 0 else 0.7
                vector[index] = 1.0 - distance
            elif str(text) == "오늘 날씨 어때":
                # Its nearest memory lands just inside the old 0.9 ceiling.
                vector[0] = 0.996
            else:
                vector[query_ids[str(text)]] = 1.0
            vectors.append(vector)
        payload = {
            "data": [
                {"index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    for memory_id, _ in BOUNDARY_SEEDS:
        assert memory_index.index_memory(memory_id, user_id)
    return user_id


def test_synthetic_seven_related_seven_unrelated_boundary_regression(tmp_path, monkeypatch):
    user_id = _prepare_boundary_fixture(tmp_path, monkeypatch)

    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "off")
    current_hits = {
        query: {
            row["id"] for row in search_memories(user_id, query, top_k=10)
            if "vector_distance" in row
        }
        for query, _ in BOUNDARY_RELATED_QUERIES
    }
    current_unrelated = [
        search_memories(user_id, query, top_k=10)
        for query in BOUNDARY_UNRELATED_QUERIES
    ]
    assert sum(expected in current_hits[query] for query, expected in BOUNDARY_RELATED_QUERIES) == 6
    assert sum(bool(rows) for rows in current_unrelated) == 0

    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "0.95")
    proposed_hits = {
        query: {
            row["id"] for row in search_memories(user_id, query, top_k=10)
            if "vector_distance" in row
        }
        for query, _ in BOUNDARY_RELATED_QUERIES
    }
    proposed_unrelated = [
        search_memories(user_id, query, top_k=10)
        for query in BOUNDARY_UNRELATED_QUERIES
    ]
    assert sum(expected in proposed_hits[query] for query, expected in BOUNDARY_RELATED_QUERIES) == 7
    assert sum(bool(rows) for rows in proposed_unrelated) == 0

    car_hit = search_memories(user_id, "내 차 연식이 어떻게 돼?", top_k=10)
    assert next(row for row in car_hit if row["id"] == "active-car")["vector_distance"] == pytest.approx(0.903)
    assert search_memories(user_id, "내 사륜차 알려줘", top_k=10) == []


def test_memory_distance_probe_prints_recall_leakage_and_gap_table(
    tmp_path, monkeypatch, capfd
):
    user_id = _prepare_boundary_fixture(tmp_path, monkeypatch)
    from scripts.memory_distance_probe import _print_table

    queries = [
        *(('관련', query, expected) for query, expected in BOUNDARY_RELATED_QUERIES),
        *(('무관', query, None) for query in BOUNDARY_UNRELATED_QUERIES),
    ]
    vectors = embeddings.embed_texts([query for _, query, _ in queries], purpose="query")
    assert vectors is not None
    _print_table(queries, vectors, dict(BOUNDARY_SEEDS), user_id, top_k=1)

    output = capfd.readouterr().out
    assert "관련 정답 최대\t무관 최근접 최소\t간격" in output
    assert "0.903\t0.899\t-0.004" in output
    assert "현행(거리 상한)\t6/7\t1/7" in output
    assert "I1-tune(거리+FTS 합의)\t6/7\t1/7" in output
    assert "I1-ko(두 구간+FTS/어간)\t7/7\t0/7" in output
    assert "거리 구간\t관련 질문\t무관 질문" in output
    assert "0.85–0.90\t0\t1" in output
    assert "0.90–0.95\t1\t0" in output
    assert all(query not in output for query, _ in BOUNDARY_RELATED_QUERIES)
    assert all(query not in output for query in BOUNDARY_UNRELATED_QUERIES)
    assert all(memory_id not in output for memory_id, _ in BOUNDARY_SEEDS)


def test_fts_agreement_recovers_a_boundary_memory_outside_fts_top_k(tmp_path, monkeypatch):
    user_id = _prepare_boundary_fixture(tmp_path, monkeypatch)
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
            "VALUES(?,?,?,?,?,?,?)",
            [
                (
                    f"z-car-decoy-{index}",
                    user_id,
                    "차 연식 2022 아이오닉 차 연식 2022 아이오닉 차 연식",
                    "합성 경계 회귀",
                    "2026-12-08",
                    "2026-12-08",
                    "active",
                )
                for index in range(6)
            ],
        )

    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "off")
    current = search_memories(user_id, "내 차 연식이 어떻게 돼?", top_k=5)
    assert "active-car" not in {row["id"] for row in current}

    monkeypatch.setenv("MEMORY_VECTOR_AGREE_DISTANCE", "0.95")
    proposed = search_memories(user_id, "내 차 연식이 어떻게 돼?", top_k=5)
    car = next((row for row in proposed if row["id"] == "active-car"), None)
    assert car is not None
    assert car["vector_distance"] == pytest.approx(0.903)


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
    monkeypatch.setenv("MEMORY_VECTOR_SURE_DISTANCE", "off")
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
