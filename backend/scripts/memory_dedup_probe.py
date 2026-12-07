"""Read-only synthetic semantic-dedup probe; real execution is user-controlled."""
from __future__ import annotations

import argparse
import math
import os
import sys

from app.services.embeddings import embed_texts

PARAPHRASES = [
    ("아침에 디카페인 오트라떼만 마심", "아침마다 카페인 없는 오트 라테를 마셔"),
    ("주말에는 자전거를 탄다", "토요일과 일요일엔 사이클링을 즐긴다"),
    ("답변은 한국어를 선호한다", "한국어로 답해 주는 것을 좋아한다"),
    ("퇴근 후 산책을 한다", "일을 마치면 걸으며 시간을 보낸다"),
    ("매운 음식은 피한다", "맵지 않은 음식을 선택한다"),
    ("회의 자료는 미리 읽는다", "미팅 전에 문서를 훑어본다"),
    ("출근할 때 지하철을 탄다", "회사에는 전철로 이동한다"),
    ("저녁에는 책을 읽는다", "밤 시간에 독서를 한다"),
    ("여행은 가을을 좋아한다", "가을철 여행을 선호한다"),
    ("주문할 때 얼음을 적게 넣는다", "음료는 아이스를 조금만 넣어 달라고 한다"),
    ("매일 아침 일기를 쓴다", "날마다 아침에 일기를 기록한다"),
    ("고양이를 좋아한다", "고양이를 보면 즐겁다"),
    ("주말에는 늦잠을 잔다", "휴일 아침에는 늦게 일어난다"),
    ("업무 알림은 이메일로 받는다", "일 관련 통지는 메일을 선호한다"),
    ("운동은 저녁에 한다", "저녁 시간에 운동하는 편이다"),
    ("매운 국물은 잘 못 먹는다", "얼큰한 국물 요리는 힘들다"),
    ("생일에는 가족과 식사한다", "생일날 가족과 함께 밥을 먹는다"),
    ("짧은 답변을 선호한다", "간결하게 설명해 주는 것을 좋아한다"),
    ("창가 자리를 좋아한다", "창문 옆 좌석을 선호한다"),
    ("여름에는 수박을 먹는다", "더운 계절엔 수박을 즐긴다"),
],
NON_DUPLICATES = [
    ("아침에 디카페인 오트라떼만 마심", "휴일에는 바다 사진을 찍는다"),
    ("주말에는 자전거를 탄다", "회의는 오후 세 시에 시작한다"),
    ("답변은 한국어를 선호한다", "겨울에는 두꺼운 외투를 입는다"),
    ("퇴근 후 산책을 한다", "새 책을 장바구니에 담았다"),
    ("매운 음식은 피한다", "내일 기차표를 예매한다"),
    ("회의 자료는 미리 읽는다", "화분에 물을 주었다"),
    ("출근할 때 지하철을 탄다", "새 신발을 주문했다"),
    ("저녁에는 책을 읽는다", "주차장 위치를 확인했다"),
    ("여행은 가을을 좋아한다", "컴퓨터의 배터리를 충전했다"),
    ("주문할 때 얼음을 적게 넣는다", "우편물을 현관에서 가져왔다"),
    ("매일 아침 일기를 쓴다", "오후에 세탁기를 돌렸다"),
    ("고양이를 좋아한다", "지갑을 책상 위에 두었다"),
    ("주말에는 늦잠을 잔다", "새로운 비밀번호를 만들었다"),
    ("업무 알림은 이메일로 받는다", "냉장고에 사과를 넣었다"),
    ("운동은 저녁에 한다", "공원에서 사진을 찍었다"),
    ("매운 국물은 잘 못 먹는다", "다음 달 달력을 샀다"),
    ("생일에는 가족과 식사한다", "택배가 문 앞에 도착했다"),
    ("짧은 답변을 선호한다", "창고의 전등을 껐다"),
    ("창가 자리를 좋아한다", "주방의 수도꼭지를 잠갔다"),
    ("여름에는 수박을 먹는다", "도서관에서 연필을 빌렸다"),
]


def distance(left: list[float], right: list[float]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right)))


def main() -> int:
    parser = argparse.ArgumentParser(description="합성 기억 의역/비중복 임베딩 거리 분포")
    parser.add_argument("--threshold", type=float, default=0.25)
    args = parser.parse_args()
    if not os.getenv("EMBEDDINGS_API_BASE"):
        print("건너뜀: EMBEDDINGS_API_BASE가 설정되지 않았습니다.")
        return 0
    pairs = PARAPHRASES + NON_DUPLICATES
    vectors = embed_texts([text for pair in pairs for text in pair], purpose="query")
    if not vectors or len(vectors) != len(pairs) * 2:
        print("건너뜀: 임베딩 응답을 받지 못했습니다.")
        return 0
    paraphrase_distances = [distance(vectors[i * 2], vectors[i * 2 + 1]) for i in range(len(pairs)) if i < len(PARAPHRASES)]
    non_duplicate_distances = [distance(vectors[i * 2], vectors[i * 2 + 1]) for i in range(len(PARAPHRASES), len(pairs))]
    print(f"합성 의역 쌍: n={len(paraphrase_distances)} min={min(paraphrase_distances):.4f} max={max(paraphrase_distances):.4f} mean={sum(paraphrase_distances)/len(paraphrase_distances):.4f}")
    print(f"합성 비중복 쌍: n={len(non_duplicate_distances)} min={min(non_duplicate_distances):.4f} max={max(non_duplicate_distances):.4f} mean={sum(non_duplicate_distances)/len(non_duplicate_distances):.4f}")
    print(f"threshold={args.threshold:.4f}; 의역 중복 판정={sum(d <= args.threshold for d in paraphrase_distances)}/{len(paraphrase_distances)}, 비중복 통과={sum(d > args.threshold for d in non_duplicate_distances)}/{len(non_duplicate_distances)}")
    print("주의: 합성 데이터 방향 확인용이며 기본값 확정과 운영 적용은 사용자 몫입니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
