from __future__ import annotations

import json
import sys
from pathlib import Path

from app import config
from app.services.embeddings import embed_texts
from app.services.memory_propose import _cosine_distance, _is_semantic_duplicate

DATA_PATH = Path(__file__).parent / "data" / "memory_dedup_pairs.jsonl"
DISTANCE_GRID = (0.18, 0.24, 0.28, 0.30, 0.34, 0.38)
MIN_PAIRS_PER_LABEL = 30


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


def _count_distance_table(
    pairs: list[dict[str, str]],
    distances: list[float],
    *,
    threshold: float,
) -> tuple[int, int]:
    recall = false_duplicates = 0
    for pair, distance in zip(pairs, distances):
        duplicate = distance <= threshold
        if pair["label"] == "duplicate" and duplicate:
            recall += 1
        elif pair["label"] == "non_duplicate" and duplicate:
            false_duplicates += 1
    return recall, false_duplicates


def _count_text_assisted(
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
    if duplicates < MIN_PAIRS_PER_LABEL or non_duplicates < MIN_PAIRS_PER_LABEL:
        print(
            f"프로브 데이터가 부족합니다. 중복/비중복을 각각 {MIN_PAIRS_PER_LABEL}쌍 이상 넣어 주세요.",
            file=sys.stderr,
        )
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
    print("합성 한국어 기억 제안 중복 프로브 (cosine distance; 낮을수록 가까움)")
    print(f"표본: 의역 {duplicates}쌍, 비중복 {non_duplicates}쌍")
    print("\n순수 거리 임계값 표 (셀: 의역 재현 / 비중복 오탐)")
    print("| 거리 임계값 | 의역 재현 | 비중복 오탐 |")
    print("|---:|---:|---:|")
    for threshold in DISTANCE_GRID:
        recall, false_duplicates = _count_distance_table(pairs, distances, threshold=threshold)
        print(f"| {threshold:.2f} | {recall}/{duplicates} | {false_duplicates}/{non_duplicates} |")

    hard_threshold = config.memory_propose_dedup_distance()
    recall, false_duplicates = _count_distance_table(pairs, distances, threshold=hard_threshold)
    print(
        f"\n현재 기본 거리(≤ {hard_threshold:.2f}): 의역 재현 {recall}/{duplicates}, "
        f"비중복 오탐 {false_duplicates}/{non_duplicates}"
    )
    text_min = config.memory_propose_dedup_text_min()
    if text_min > 0:
        soft_recall, soft_false = _count_text_assisted(
            pairs,
            distances,
            hard_threshold=hard_threshold,
            soft_threshold=config.memory_propose_dedup_soft_distance(),
            text_min=text_min,
        )
        print(
            f"선택 텍스트 보조(최소 {text_min:.2f}): 의역 재현 {soft_recall}/{duplicates}, "
            f"비중복 오탐 {soft_false}/{non_duplicates}"
        )
    else:
        print("텍스트 유사도 보조: 꺼짐 (MEMORY_PROPOSE_DEDUP_TEXT_MIN=0)")

    duplicate_distances = [distance for pair, distance in zip(pairs, distances) if pair["label"] == "duplicate"]
    distinct_distances = [distance for pair, distance in zip(pairs, distances) if pair["label"] == "non_duplicate"]
    if duplicate_distances and distinct_distances:
        print(
            f"거리 범위: 의역 {min(duplicate_distances):.4f}–{max(duplicate_distances):.4f}; "
            f"비중복 {min(distinct_distances):.4f}–{max(distinct_distances):.4f}"
        )
    print("표본은 합성 데이터입니다. 운영 임계값을 자동으로 변경하지 않습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
