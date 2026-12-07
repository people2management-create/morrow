#!/usr/bin/env python3
"""Compare synthetic memory/query distances against the configured embedding API."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app import config  # noqa: E402
from app.database import get_db, init_db  # noqa: E402
from app.services.embeddings import embed_texts  # noqa: E402
from app.services.memory_index import ensure_memory_vector_store, index_memory  # noqa: E402


DEFAULT_SEEDS = [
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
DEFAULT_QUERIES = [
    ("관련", "내 차 연식 알려줘"),
    ("관련", "내 생일이 언제야"),
    ("관련", "교토에서 선호하는 숙소가 뭐야?"),
    ("관련", "좋아하는 커피가 뭐야?"),
    ("관련", "업무 보고서 작성 방식은?"),
    ("무관", "오늘 날씨 어때"),
    ("무관", "나는 어디서 무엇을 했지?"),
    ("무관", "김치찌개 끓이는 법"),
    ("무관", "오늘 서울 미세먼지 어때?"),
    ("무관", "비트코인 가격 알려줘"),
    ("무관", "이번 주 영화 추천해 줘"),
    ("무관", "프랑스어로 인사하는 법"),
    ("무관", "해운대 맛집 추천"),
    ("무관", "식물에 물 주는 주기"),
    ("무관", "프로그램 오류 해결 방법"),
]


def _read_records(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(parsed, dict):
        parsed = parsed.get("items", parsed.get("memories", parsed.get("queries")))
    if not isinstance(parsed, list):
        raise ValueError(f"JSON 배열 또는 JSONL이 필요합니다: {path}")
    return parsed


def load_seeds(path: Path | None) -> list[tuple[str, str]]:
    if path is None:
        return list(DEFAULT_SEEDS)
    records = _read_records(path)
    seeds: list[tuple[str, str]] = []
    for index, record in enumerate(records, 1):
        if isinstance(record, str):
            memory_id, content = f"seed-{index:03d}", record
        elif isinstance(record, dict):
            memory_id = str(record.get("id") or f"seed-{index:03d}")
            content = str(record.get("content", ""))
        else:
            raise ValueError(f"기억 항목은 문자열 또는 객체여야 합니다: {index}")
        if not content.strip():
            raise ValueError(f"빈 기억은 사용할 수 없습니다: {index}")
        seeds.append((memory_id, content))
    if not seeds:
        raise ValueError("기억 시드는 1개 이상이어야 합니다")
    if len({memory_id for memory_id, _ in seeds}) != len(seeds):
        raise ValueError("기억 ID는 중복될 수 없습니다")
    return seeds


def load_queries(path: Path | None) -> list[tuple[str, str]]:
    if path is None:
        return list(DEFAULT_QUERIES)
    records = _read_records(path)
    queries: list[tuple[str, str]] = []
    for record in records:
        if isinstance(record, str):
            label, query = "사용자", record
        elif isinstance(record, dict):
            label = str(record.get("kind", record.get("label", "사용자")))
            query = str(record.get("query", ""))
        else:
            raise ValueError("질문 항목은 문자열 또는 객체여야 합니다")
        if query.strip():
            queries.append((label, query.strip()))
    if not queries:
        raise ValueError("질문은 1개 이상이어야 합니다")
    return queries


def _print_table(
    queries: list[tuple[str, str]],
    vectors: list[list[float]],
    seed_by_id: dict[str, str],
    top_k: int,
) -> None:
    with get_db() as conn:
        if not ensure_memory_vector_store(conn):
            raise RuntimeError("sqlite-vec 기억 벡터 저장소를 사용할 수 없습니다")
        vector_count = int(conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0])
        candidate_k = min(max(1, config.rag_vector_max_k()), vector_count)
        for (label, query), vector in zip(queries, vectors, strict=True):
            rows = conn.execute(
                "SELECT memory_id,distance FROM memory_vectors "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (json.dumps(vector, separators=(",", ":")), candidate_k),
            ).fetchall()
            top = [
                f"{row['memory_id']}={float(row['distance']):.3f}"
                for row in rows[:top_k]
            ]
            if not top:
                top = ["결과 없음"]
            print(f"{label}\t{query}\t" + ", ".join(top))


def run(args: argparse.Namespace) -> int:
    if not config.embeddings_api_base():
        print("건너뜀: EMBEDDINGS_API_BASE가 설정되지 않았습니다.")
        return 0
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        print("오류: sqlite-vec 패키지가 필요합니다.", file=sys.stderr)
        return 1

    try:
        seeds = load_seeds(args.seeds)
        queries = load_queries(args.queries)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"입력 파일 오류: {exc}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="morrow-memory-distance-") as scratch:
        scratch_dir = Path(scratch)
        config.DB_PATH = scratch_dir / "probe.sqlite3"
        init_db()
        user_id = f"memory-distance-probe-{uuid.uuid4()}"
        with get_db() as conn:
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, f"{user_id}@example.test", "synthetic-probe", "2026-12-08"),
            )
            for memory_id, content in seeds:
                conn.execute(
                    "INSERT INTO memories(id,user_id,content,source,created_at,updated_at,status) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (memory_id, user_id, content, "합성 프로브 시드", "2026-12-08", "2026-12-08", "active"),
                )

        indexed = sum(int(index_memory(memory_id, user_id)) for memory_id, _ in seeds)
        if indexed != len(seeds):
            print(
                f"임베딩 실패: 시드 {len(seeds)}개 중 {indexed}개만 색인되었습니다. "
                "기존 임베딩 서버의 상태를 확인하세요.",
                file=sys.stderr,
            )
            return 1

        query_vectors = embed_texts([query for _, query in queries], purpose="query")
        if query_vectors is None or len(query_vectors) != len(queries):
            print("임베딩 실패: 질문 벡터를 가져오지 못했습니다.", file=sys.stderr)
            return 1

        print("I1 기억 거리 프로브 — 합성 시드·임시 DB; 기존 임베딩 endpoint만 호출")
        print(f"임베딩 서버의 쓰기·설정 변경 없음; 시드 {len(seeds)}개, 질문 {len(queries)}개, 상위 {args.top_k}개")
        print("종류\t질문\tmemory_id=거리 (낮을수록 가까움)")
        seed_by_id = dict(seeds)
        _print_table(queries, query_vectors, seed_by_id, args.top_k)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=Path, help="합성 기억 파일(JSON 배열 또는 JSONL; id/content)")
    parser.add_argument("--queries", type=Path, help="질문 파일(JSON 배열 또는 JSONL; query/kind)")
    parser.add_argument("--top-k", type=int, default=5, help="질문별 출력할 상위 거리 수(기본 5)")
    args = parser.parse_args()
    if not 1 <= args.top_k <= 50:
        parser.error("--top-k는 1–50이어야 합니다")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
