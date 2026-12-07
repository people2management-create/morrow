"""Read-only embedding distance probe for synthetic memory-search data.

Run from ``backend/`` as ``python scripts/memory_distance_probe.py``.  The
script never starts a provider or writes a database; it only calls the
configured embeddings endpoint when EMBEDDINGS_API_BASE is set.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

# Allow ``python backend/scripts/...`` from the repository root as well as
# ``python scripts/...`` from backend/.
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.embeddings import embed_texts  # noqa: E402

DEFAULT_MEMORIES = [
    "차 연식은 2022년식 아이오닉 5다",
    "내 생일이 1990년 5월 12일이다",
    "내가 교토에서 묵을 숙소는 조용한 곳을 선호한다",
    "내가 좋아하는 커피는 아이스 아메리카노다",
    "반려묘 이름은 나비다",
    "업무 보고서는 간결한 한국어로 작성한다",
    "차량 보험은 7월에 갱신한다",
    "주말에는 산책을 즐긴다",
    "아침에는 녹차를 마신다",
    "회의는 오후가 편하다",
    "짐은 가볍게 챙긴다",
    "식당은 예약이 가능한 곳을 선호한다",
    "문서는 날짜순으로 정리한다",
    "업무 대화는 한국어로 한다",
    "주 3회 수영한다",
    "주말에는 사진을 찍는다",
]
DEFAULT_QUESTIONS = [
    "내 차 연식이 어떻게 돼?",
    "생일이 언제야?",
    "교토 숙소 선호가 뭐야?",
    "좋아하는 커피가 뭐야?",
    "반려묘 이름이 뭐야?",
    "오늘 날씨 어때",
    "나는 어디서 무엇을 했지",
    "김치찌개 끓이는 법",
    "이번 주 주식 전망은 어때",
    "서울 맛집 추천해줘",
    "회의실 예약 방법 알려줘",
    "새 노트북을 사고 싶어",
    "주말 영화 상영 시간",
    "운동화 세탁 방법",
    "지하철 막차 시간",
]


def _load_strings(path: str | None, default: list[str], key: str) -> list[str]:
    if not path:
        return default
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload[key]
    if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
        raise ValueError(f"{path} must contain a JSON string list or an object with {key!r}")
    return payload


def _distance(left: list[float], right: list[float]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", help="JSON list/object containing synthetic memory strings")
    parser.add_argument("--questions-file", help="JSON list/object containing query strings")
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()

    if not os.getenv("EMBEDDINGS_API_BASE", "").strip():
        print("건너뜀: EMBEDDINGS_API_BASE가 설정되지 않아 임베딩 서버를 호출하지 않습니다.")
        return 0

    memories = _load_strings(args.seed_file, DEFAULT_MEMORIES, "memories")
    questions = _load_strings(args.questions_file, DEFAULT_QUESTIONS, "questions")
    vectors = embed_texts(memories + questions, purpose="query")
    if not vectors:
        print("건너뜀: 임베딩 서버에서 벡터를 받지 못했습니다.")
        return 0
    memory_vectors = vectors[: len(memories)]
    question_vectors = vectors[len(memories) :]
    print(f"synthetic memories={len(memories)} questions={len(questions)} top_k={max(1, args.top_k)}")
    for question, query_vector in zip(questions, question_vectors):
        ranked = sorted(
            ((_distance(query_vector, vector), index, memory) for index, (vector, memory) in enumerate(zip(memory_vectors, memories))),
            key=lambda row: (row[0], row[1]),
        )[: max(1, args.top_k)]
        print(f"\n질문: {question}")
        for distance, _, memory in ranked:
            print(f"  distance={distance:.4f}  memory={memory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
