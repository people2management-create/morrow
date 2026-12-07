from __future__ import annotations

import statistics
import sys

from app import config
from app.services.embeddings import embed_texts
from app.services.memory_propose import _cosine_distance

PARAPHRASE_PAIRS = (
    ("평일 아침에는 차를 마시는 편이다", "주중 오전마다 차 한 잔을 즐긴다"),
    ("업무 메모를 간단하게 남기는 것을 선호한다", "일할 때는 짧은 메모를 적는 편이 좋다"),
    ("주말에는 동네를 걷는 것을 좋아한다", "쉬는 날이면 집 근처를 산책하곤 한다"),
    ("설명을 한국어로 받는 것이 편하다", "한국어로 안내해 주면 이해하기 쉽다"),
    ("저녁에는 화면 밝기를 낮추는 편이다", "밤에는 디스플레이를 어둡게 설정한다"),
    ("새로운 카페를 찾아다니는 것을 즐긴다", "가끔 처음 가는 카페를 방문하는 게 좋다"),
    ("음악을 들으며 책 읽는 시간을 좋아한다", "독서할 때 음악을 함께 듣는 편이다"),
    ("복잡한 일정은 달력에 미리 적어 둔다", "바쁜 약속은 사전에 캘린더에 기록한다"),
    ("물건은 제자리에 두는 편이다", "사용한 물건을 원래 위치에 놓는다"),
    ("매운 음식보다 담백한 음식을 좋아한다", "자극적인 요리보다는 순한 맛을 선호한다"),
    ("이동할 때는 대중교통을 자주 이용한다", "밖에 나가면 버스나 지하철을 주로 탄다"),
    ("주말 아침에 빵을 굽는 편이다", "쉬는 날 오전에는 집에서 빵을 만들어 본다"),
    ("사진은 자연광에서 찍는 것을 선호한다", "창가의 햇빛을 활용해 사진을 찍는 게 좋다"),
    ("긴 글은 소제목이 있으면 읽기 편하다", "문단 제목을 붙인 긴 글을 더 쉽게 읽는다"),
    ("배터리를 아끼려고 화면 밝기를 낮춘다", "전력을 절약하려고 디스플레이 밝기를 줄인다"),
    ("걷기 운동을 꾸준히 하려고 한다", "규칙적으로 산책하며 몸을 움직이려 한다"),
    ("새로운 내용을 배울 때 예시가 도움이 된다", "공부할 때 구체적인 사례가 있으면 이해가 빠르다"),
    ("커피는 오후 늦게 마시지 않는다", "늦은 오후에는 카페인 음료를 피하는 편이다"),
    ("여행 일정에는 쉬는 시간을 넣어 둔다", "여행 계획을 짤 때 여유 시간을 확보한다"),
    ("사용하지 않는 앱 알림은 꺼 둔다", "불필요한 앱의 푸시 알림을 끄는 편이다"),
)

NON_DUPLICATE_PAIRS = (
    ("평일 아침에는 차를 마신다", "주말 오후에는 자전거를 정비한다"),
    ("업무 메모를 짧게 쓴다", "비 오는 날에는 창문을 닫는다"),
    ("동네 산책을 즐긴다", "파란색 접시를 모은다"),
    ("한국어 안내가 편하다", "화분에 허브 씨앗을 심는다"),
    ("저녁에는 화면을 어둡게 한다", "오전에는 현관을 청소한다"),
    ("새 카페에 가는 것을 좋아한다", "종이 상자를 크기별로 정리한다"),
    ("책을 읽을 때 음악을 듣는다", "자전거 바퀴의 공기를 확인한다"),
    ("약속을 달력에 적어 둔다", "수프에 후추를 넣지 않는다"),
    ("물건을 제자리에 둔다", "창가에서 작은 토마토를 기른다"),
    ("담백한 음식을 선호한다", "낡은 지도책을 펼쳐 본다"),
    ("버스와 지하철을 자주 탄다", "저녁마다 종이접기를 연습한다"),
    ("집에서 빵을 만들어 본다", "휴대전화 케이스를 투명한 것으로 쓴다"),
    ("자연광으로 사진을 찍는다", "여행 가방에 작은 수건을 챙긴다"),
    ("소제목이 있는 글을 읽기 편하다", "우산은 문 옆에 걸어 둔다"),
    ("화면 밝기를 낮춰 배터리를 아낀다", "토요일에는 시장에서 꽃을 산다"),
    ("산책으로 몸을 움직인다", "책상 서랍에 연필을 모아 둔다"),
    ("공부할 때 구체적인 예시가 필요하다", "감귤은 냉장고 아래 칸에 둔다"),
    ("오후 늦게 커피를 마시지 않는다", "창문에 작은 방울 장식을 단다"),
    ("여행 계획에 쉬는 시간을 넣는다", "주방 타이머를 파란색으로 바꾼다"),
    ("불필요한 앱 알림을 꺼 둔다", "책장 맨 위에 작은 종을 올려 둔다"),
)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = round((len(ordered) - 1) * fraction)
    return ordered[position]


def _summary(label: str, values: list[float]) -> None:
    print(
        f"{label}: n={len(values)}, min={min(values):.4f}, "
        f"p50={statistics.median(values):.4f}, p90={_percentile(values, 0.90):.4f}, max={max(values):.4f}"
    )


def main() -> int:
    if not config.embeddings_api_base():
        print("건너뜀: EMBEDDINGS_API_BASE가 설정되지 않았습니다.")
        return 0
    if len(PARAPHRASE_PAIRS) < 20 or len(NON_DUPLICATE_PAIRS) < 20:
        print("프로브 데이터가 부족합니다.", file=sys.stderr)
        return 1

    pairs = [*PARAPHRASE_PAIRS, *NON_DUPLICATE_PAIRS]
    texts = [text for pair in pairs for text in pair]
    vectors = embed_texts(texts, purpose="query")
    if not vectors or len(vectors) != len(texts):
        print("건너뜀: 임베딩 제공자를 사용할 수 없습니다.")
        return 0

    distances = [
        _cosine_distance(vectors[index * 2], vectors[index * 2 + 1])
        for index in range(len(pairs))
    ]
    paraphrase_distances = distances[:len(PARAPHRASE_PAIRS)]
    non_duplicate_distances = distances[len(PARAPHRASE_PAIRS):]
    print("합성 한국어 제안 중복 프로브 (cosine distance; 낮을수록 가까움)")
    _summary("의역 쌍", paraphrase_distances)
    _summary("비중복 쌍", non_duplicate_distances)

    safe_thresholds = [
        threshold
        for threshold in sorted({0.0, *paraphrase_distances})
        if not any(distance <= threshold for distance in non_duplicate_distances)
    ]
    recommended = max(safe_thresholds, default=0.0)
    caught = sum(distance <= recommended for distance in paraphrase_distances)
    false_positives = sum(distance <= recommended for distance in non_duplicate_distances)
    if recommended == 0.0:
        print("권장 임계값: 0.00 (비중복 오탐 없이 잡히는 의역이 없어 의미 비교를 우선 끄고 검토하세요.)")
    else:
        print(
            f"권장 임계값(참고): {recommended:.4f} — 의역 {caught}/20 포착, "
            f"비중복 오탐 {false_positives}/20"
        )
    print("표본이 합성 데이터 40쌍이므로 운영 반영 전 거리를 검토하고 MEMORY_PROPOSE_DEDUP_DISTANCE를 직접 조정하세요.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
