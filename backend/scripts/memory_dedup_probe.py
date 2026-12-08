from __future__ import annotations

import json
import sys
from pathlib import Path

from app import config
from app.services.embeddings import embed_texts
from app.services.memory_propose import _cosine_distance, _is_semantic_duplicate

DATA_PATH = Path(__file__).parent / "data" / "memory_dedup_pairs.jsonl"
SOFT_DISTANCE_GRID = (0.20, 0.24, 0.28, 0.32, 0.36)
TEXT_MIN_GRID = (0.35, 0.40, 0.45, 0.50, 0.55)


def _load_pairs() -> list[dict[str, str]]:
    pairs = []
    for line_number, raw_line in enumerate(DATA_PATH.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            item = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{DATA_PATH.name}:{line_number}: invalid JSON") from exc
        if (
            not isinstance(item, dict)
            or item.get("label") not in {"duplicate", "non_duplicate"}
            or not isinstance(item.get("left"), str)
            or not isinstance(item.get("right"), str)
        ):
            raise ValueError(f"{DATA_PATH.name}:{line_number}: expected label/left/right")
        pairs.append({
            "id": str(item.get("id", line_number)),
            "label": item["label"],
            "left": item["left"],
            "right": item["right"],
        })
    return pairs


def _count_table(
    pairs: list[dict[str, str]],
    distances: list[float],
    *,
    hard_threshold: float,
    soft_threshold: float,
    text_min: float,
) -> tuple[int, int]:
    recall = false_duplicates = 0
    for pair, distance in zip(pairs, distances):
        duplicate = _is_semantic_duplicate(
            distance,
            pair["left"],
            pair["right"],
            hard_threshold=hard_threshold,
            soft_threshold=soft_threshold,
            text_min=text_min,
        )
        if pair["label"] == "duplicate" and duplicate:
            recall += 1
        elif pair["label"] == "non_duplicate" and duplicate:
            false_duplicates += 1
    return recall, false_duplicates


def main() -> int:
    if not config.embeddings_api_base():
        print("건너뜀: EMBEDDINGS_API_BASE가 설정되지 않았습니다.")
        return 0
    try:
        pairs = _load_pairs()
    except (OSError, ValueError) as exc:
        print(f"프로브 데이터 오류: {exc}", file=sys.stderr)
        return 1

    duplicates = sum(pair["label"] == "duplicate" for pair in pairs)
    non_duplicates = sum(pair["label"] == "non_duplicate" for pair in pairs)
    if duplicates < 20 or non_duplicates < 20:
        print("프로브 데이터가 부족합니다. 중복/비중복을 각각 20쌍 이상 넣어 주세요.", file=sys.stderr)
        return 1

    texts = [text for pair in pairs for text in (pair["left"], pair["right"])]
    try:
        vectors = embed_texts(texts, purpose="query")
    except Exception as exc:
        print(f"건너뜀: 임베딩 제공자를 사용할 수 없습니다 ({type(exc).__name__}).")
        return 0
    if not vectors or len(vectors) != len(texts):
        print("건너뜀: 임베딩 제공자를 사용할 수 없습니다.")
        return 0

    distances = [
        _cosine_distance(vectors[index * 2], vectors[index * 2 + 1])
        for index in range(len(pairs))
    ]
    hard_threshold = config.memory_propose_dedup_distance()
    duplicate_distances = [distance for pair, distance in zip(pairs, distances) if pair["label"] == "duplicate"]
    distinct_distances = [distance for pair, distance in zip(pairs, distances) if pair["label"] == "non_duplicate"]
    hard_recall, hard_false = _count_table(
        pairs,
        distances,
        hard_threshold=hard_threshold,
        soft_threshold=0.0,
        text_min=1.0,
    )

    print("합성 한국어 기억 제안 중복 프로브 (cosine distance; 낮을수록 가까움)")
    print(f"표본: 의역 {duplicates}쌍, 비중복 {non_duplicates}쌍")
    print(
        f"하드 거리만 (≤ {hard_threshold:.2f}): 의역 재현 {hard_recall}/{duplicates}, "
        f"비중복 오탐 {hard_false}/{non_duplicates}"
    )
    print("\n소프트 거리 × 문자 바이그램 Dice 격자 (셀: 의역 재현 / 비중복 오탐)")
    header = "| 소프트 거리 \\ 텍스트 최소 | " + " | ".join(f"{threshold:.2f}" for threshold in TEXT_MIN_GRID) + " |"
    print(header)
    print("|---|" + "---:|" * len(TEXT_MIN_GRID))
    for soft_threshold in SOFT_DISTANCE_GRID:
        cells = []
        for text_min in TEXT_MIN_GRID:
            recall, false_duplicates = _count_table(
                pairs,
                distances,
                hard_threshold=hard_threshold,
                soft_threshold=soft_threshold,
                text_min=text_min,
            )
            cells.append(f"{recall}/{duplicates} · FP {false_duplicates}/{non_duplicates}")
        print(f"| {soft_threshold:.2f} | " + " | ".join(cells) + " |")

    default_recall, default_false = _count_table(
        pairs,
        distances,
        hard_threshold=hard_threshold,
        soft_threshold=0.32,
        text_min=0.45,
    )
    print(
        f"\n잠정 기본값(소프트 거리 0.32, 텍스트 최소 0.45): 의역 재현 "
        f"{default_recall}/{duplicates}, 비중복 오탐 {default_false}/{non_duplicates}; "
        "목표는 재현율 ≥90% 및 오탐 0입니다. 미달이면 조합 규칙을 자동 변경하지 말고 결과와 함께 검토하세요."
    )
    if duplicate_distances and distinct_distances:
        print(
            f"거리 범위: 의역 {min(duplicate_distances):.4f}–{max(duplicate_distances):.4f}; "
            f"비중복 {min(distinct_distances):.4f}–{max(distinct_distances):.4f}"
        )
    print("표본은 합성 데이터입니다. 운영 임계값을 자동으로 변경하지 않습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
