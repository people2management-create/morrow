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
from app.services.memory_search import (  # noqa: E402
    _fts_query,
    _memory_fts_match_ids,
    _memory_vector_distance_allowed,
)
from app.services.ko_morph import has_shared_content_stem  # noqa: E402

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
    ("관련", "내 차 연식 알려줘", "active-car"),
    ("관련", "내 생일이 언제야", "active-birthday"),
    ("관련", "교토에서 선호하는 숙소가 뭐야?", "active-kyoto"),
    ("관련", "좋아하는 커피가 뭐야?", "active-coffee"),
    ("관련", "반려묘 이름이 뭐야?", "active-cat"),
    ("관련", "업무 보고서 작성 방식은?", "active-style"),
    ("관련", "내 차량 보험 언제 갱신?", "active-vehicle"),
    ("무관", "오늘 날씨 어때", None),
    ("무관", "나는 어디서 무엇을 했지?", None),
    ("무관", "김치찌개 끓이는 법", None),
    ("무관", "오늘 서울 미세먼지 어때?", None),
    ("무관", "비트코인 가격 알려줘", None),
    ("무관", "이번 주 영화 추천해 줘", None),
    ("무관", "프랑스어로 인사하는 법", None),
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


def load_queries(path: Path | None) -> list[tuple[str, str, str | None]]:
    if path is None:
        return list(DEFAULT_QUERIES)
    records = _read_records(path)
    queries: list[tuple[str, str, str | None]] = []
    for record in records:
        if isinstance(record, str):
            label, query, expected_id = "무관", record, None
        elif isinstance(record, dict):
            label = str(record.get("kind", record.get("label", "사용자")))
            query = str(record.get("query", ""))
            expected = record.get("expected_memory_id", record.get("memory_id"))
            expected_id = str(expected) if expected else None
        else:
            raise ValueError("질문 항목은 문자열 또는 객체여야 합니다")
        if query.strip():
            queries.append((label, query.strip(), expected_id))
    if not queries:
        raise ValueError("질문은 1개 이상이어야 합니다")
    return queries


def _is_unrelated(label: str, expected_id: str | None) -> bool:
    return expected_id is None and label.strip().lower() in {"무관", "unrelated", "irrelevant"}


def _format_ratio(count: int, total: int) -> str:
    return f"{count}/{total}" if total else "해당 없음"


def _print_table(
    queries: list[tuple[str, str, str | None]],
    vectors: list[list[float]],
    seed_by_id: dict[str, str],
    user_id: str,
    top_k: int,
) -> None:
    results: list[dict[str, Any]] = []
    with get_db() as conn:
        if not ensure_memory_vector_store(conn):
            raise RuntimeError("sqlite-vec 기억 벡터 저장소를 사용할 수 없습니다")
        vector_count = int(conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0])
        candidate_k = min(max(1, config.rag_vector_max_k()), vector_count)
        seed_ids = list(seed_by_id)
        for (label, query, expected_id), vector in zip(queries, vectors, strict=True):
            rows = conn.execute(
                "SELECT memory_id,distance FROM memory_vectors "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (json.dumps(vector, separators=(",", ":")), candidate_k),
            ).fetchall()
            distances = {str(row["memory_id"]): float(row["distance"]) for row in rows}
            fts_ids = _memory_fts_match_ids(conn, seed_ids, user_id, _fts_query(query))
            max_distance = config.memory_vector_max_distance()
            agree_distance = config.memory_vector_agree_distance()
            sure_distance = config.memory_vector_sure_distance()
            stem_ids = {
                memory_id
                for memory_id, content in seed_by_id.items()
                if has_shared_content_stem(query, content)
            }
            current_ids = {
                memory_id for memory_id, distance in distances.items()
                if max_distance is None or distance <= max_distance
            }
            legacy_ids = {
                memory_id for memory_id, distance in distances.items()
                if _memory_vector_distance_allowed(
                    distance, max_distance, agree_distance, memory_id in fts_ids
                )
            }
            proposed_ids = {
                memory_id for memory_id, distance in distances.items()
                if _memory_vector_distance_allowed(
                    distance,
                    max_distance,
                    agree_distance,
                    memory_id in fts_ids,
                    memory_id in stem_ids,
                    sure_distance,
                )
            }
            results.append({
                "label": label,
                "query_index": len(results) + 1,
                "expected_id": expected_id,
                "distances": distances,
                "fts_ids": fts_ids,
                "stem_ids": stem_ids,
                "current_ids": current_ids,
                "legacy_ids": legacy_ids,
                "proposed_ids": proposed_ids,
                "nearest": rows[:top_k],
            })

    print("종류\t질문 번호\t기대 기억 거리\t최근접 후보 거리\tFTS/어간 일치")
    for result in results:
        kind = (
            "관련" if result["expected_id"] else
            "무관" if _is_unrelated(result["label"], result["expected_id"]) else
            "기타"
        )
        nearest = ", ".join(
            f"{rank}위={float(row['distance']):.3f}"
            for rank, row in enumerate(result["nearest"], 1)
        ) or "결과 없음"
        expected_distance = result["distances"].get(result["expected_id"])
        lexical = []
        if result["expected_id"] in result["fts_ids"]:
            lexical.append("FTS")
        if result["expected_id"] in result["stem_ids"]:
            lexical.append("어간")
        expected_display = (
            f"{expected_distance:.3f}" if expected_distance is not None else "-"
        )
        print(
            f"{kind}\t{result['query_index']}\t"
            f"{expected_display}\t{nearest}\t{'+'.join(lexical) or '-'}"
        )

    related = [result for result in results if result["expected_id"]]
    unrelated = [result for result in results if _is_unrelated(result["label"], result["expected_id"])]
    target_distances = [
        result["distances"][result["expected_id"]]
        for result in related
        if result["expected_id"] in result["distances"]
    ]
    unrelated_nearest = [
        min(result["distances"].values())
        for result in unrelated
        if result["distances"]
    ]
    if target_distances and unrelated_nearest:
        related_max = max(target_distances)
        unrelated_min = min(unrelated_nearest)
        gap = unrelated_min - related_max
        gap_row = f"{related_max:.3f}\t{unrelated_min:.3f}\t{gap:+.3f}"
    else:
        gap_row = "측정 불가\t측정 불가\t측정 불가"

    def recall(rule: str) -> int:
        return sum(result["expected_id"] in result[f"{rule}_ids"] for result in related)

    def leakage(rule: str) -> int:
        return sum(bool(result[f"{rule}_ids"]) for result in unrelated)

    sure = sure_distance if sure_distance is not None else 0.85
    ceiling = max_distance if max_distance is not None else 0.9
    agree = agree_distance if agree_distance is not None else 0.95

    def representative_distance(result: dict[str, Any]) -> float | None:
        expected = result["expected_id"]
        if expected:
            value = result["distances"].get(expected)
            return float(value) if value is not None else None
        return min(result["distances"].values()) if result["distances"] else None

    def bucket_index(distance: float | None) -> int:
        if distance is None or distance > agree:
            return 3
        if distance <= sure:
            return 0
        if distance <= ceiling:
            return 1
        return 2

    related_buckets = [0, 0, 0, 0]
    unrelated_buckets = [0, 0, 0, 0]
    for result in related:
        related_buckets[bucket_index(representative_distance(result))] += 1
    for result in unrelated:
        unrelated_buckets[bucket_index(representative_distance(result))] += 1

    print("\n거리 구간\t관련 질문\t무관 질문")
    bucket_labels = (
        f"≤{sure:.2f}",
        f"{sure:.2f}–{ceiling:.2f}",
        f"{ceiling:.2f}–{agree:.2f}",
        f">{agree:.2f}/없음",
    )
    for index, label in enumerate(bucket_labels):
        print(f"{label}\t{related_buckets[index]}\t{unrelated_buckets[index]}")

    print("\n거리 분리")
    print("관련 정답 최대\t무관 최근접 최소\t간격(무관 최소-관련 최대)")
    print(gap_row)
    print("\n규칙\t벡터 관련 재현\t무관 누출 질문")
    print(
        f"현행(거리 상한)\t{_format_ratio(recall('current'), len(related))}\t"
        f"{_format_ratio(leakage('current'), len(unrelated))}"
    )
    print(
        f"I1-tune(거리+FTS 합의)\t{_format_ratio(recall('legacy'), len(related))}\t"
        f"{_format_ratio(leakage('legacy'), len(unrelated))}"
    )
    print(
        f"I1-ko(두 구간+FTS/어간)\t{_format_ratio(recall('proposed'), len(related))}\t"
        f"{_format_ratio(leakage('proposed'), len(unrelated))}"
    )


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
        seed_ids = {memory_id for memory_id, _ in seeds}
        if any(expected_id and expected_id not in seed_ids for _, _, expected_id in queries):
            raise ValueError("expected_memory_id는 입력 시드의 id와 일치해야 합니다")
    except (OSError, ValueError, json.JSONDecodeError):
        print("입력 파일 오류: 제공된 합성 JSON을 확인하세요.", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="morrow-memory-distance-") as scratch:
        scratch_dir = Path(scratch)
        config.DB_PATH = scratch_dir / "probe.sqlite3"
        init_db()
        user_id = f"memory-distance-probe-{uuid.uuid4()}"
        with get_db() as conn:
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, f"{user_id}@example.com", "synthetic-probe", "2026-12-08"),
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

        query_vectors = embed_texts([query for _, query, _ in queries], purpose="query")
        if query_vectors is None or len(query_vectors) != len(queries):
            print("임베딩 실패: 질문 벡터를 가져오지 못했습니다.", file=sys.stderr)
            return 1

        print("I1 기억 거리 프로브 — 합성 시드·임시 DB; 기존 임베딩 endpoint만 호출")
        print(f"임베딩 서버의 쓰기·설정 변경 없음; 시드 {len(seeds)}개, 질문 {len(queries)}개, 상위 {args.top_k}개")
        print(
            f"최대 거리={config.memory_vector_max_distance()} / "
            f"확실 거리={config.memory_vector_sure_distance()} / "
            f"경계 합의 거리={config.memory_vector_agree_distance()}"
        )
        _print_table(queries, query_vectors, dict(seeds), user_id, args.top_k)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=Path, help="합성 기억 파일(JSON 배열 또는 JSONL; id/content)")
    parser.add_argument("--queries", type=Path, help="JSON 배열 또는 JSONL; query/kind/expected_memory_id")
    parser.add_argument("--top-k", type=int, default=5, help="질문별 출력할 상위 거리 수(기본 5)")
    args = parser.parse_args()
    if not 1 <= args.top_k <= 50:
        parser.error("--top-k는 1–50이어야 합니다")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
