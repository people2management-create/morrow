from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

LABELS = {"relevant", "partial", "irrelevant"}
TYPES = {"exact", "paraphrase", "irrelevant"}

SYNTHETIC_DOCUMENTS = [
    ("한결소프트 취업규칙", "근무시간은 월요일부터 금요일까지 오전 아홉 시부터 오후 여섯 시까지이며 점심시간은 한 시간이다."),
    ("한결소프트 취업규칙", "연차휴가는 입사 첫해 매월 개근하면 하루를 부여하고, 1년 이상 근무자는 연 15일을 부여한다."),
    ("한결소프트 취업규칙", "배우자 출산휴가는 신청일로부터 90일 안에 사용해야 하며 유급 10일을 보장한다."),
    ("한결소프트 취업규칙", "재택근무는 팀장 승인 후 주 2회까지 가능하고 보안이 필요한 업무는 사무실에서 수행한다."),
    ("한결소프트 취업규칙", "퇴직 예정자는 원활한 인수인계를 위해 최소 30일 전에 사직 의사를 알린다."),
    ("한결소프트 취업규칙", "직장 내 괴롭힘을 알게 된 구성원은 인사팀 또는 익명 신고 채널에 신고할 수 있다."),
    ("한결소프트 취업규칙", "평가 결과에 이의가 있는 구성원은 결과 통지 후 7일 안에 재심을 신청할 수 있다."),
    ("한결소프트 취업규칙", "회사는 업무에 필요한 노트북과 보안 소프트웨어를 지급하고 퇴사 시 반납받는다."),
    ("한결소프트 취업규칙", "출장 교통비는 대중교통 실비를 원칙으로 하며 영수증을 첨부해야 한다."),
    ("한결소프트 취업규칙", "급여는 매월 25일에 지급하며 지급일이 휴일이면 직전 영업일에 지급한다."),
    ("한결소프트 복리후생 안내", "식대는 근무일마다 1만원 한도로 지원하며 법인카드 또는 식권으로 사용한다."),
    ("한결소프트 복리후생 안내", "건강검진은 매년 1회 지원하고 검진일은 근무한 날로 인정한다."),
    ("한결소프트 복리후생 안내", "도서 구입비는 연간 20만원까지 지원하며 업무 관련 도서가 대상이다."),
    ("한결소프트 복리후생 안내", "자기계발비는 외국어와 직무 교육에 사용할 수 있고 연간 한도는 30만원이다."),
    ("한결소프트 복리후생 안내", "경조금은 결혼, 출산, 조의 등 경조사 종류에 따라 정해진 금액을 지급한다."),
    ("한결소프트 복리후생 안내", "장기근속 포상은 3년, 5년, 10년 근속 시 휴가와 상품을 제공한다."),
    ("한결소프트 복리후생 안내", "사내 동호회는 구성원 5명 이상이면 등록할 수 있고 활동비를 신청할 수 있다."),
    ("한결소프트 복리후생 안내", "통신비는 외근이 잦은 직무에 한해 월 5만원까지 지원한다."),
    ("한결소프트 복리후생 안내", "휴양시설 이용권은 추첨으로 배정하며 성수기에는 이용 기간을 제한할 수 있다."),
    ("한결소프트 복리후생 안내", "육아 지원을 위해 만 8세 이하 자녀의 보육료 일부를 지원한다."),
]

QUERIES = [
    ("q01", "근무 시간은 어떻게 되나요?", "exact", 0),
    ("q02", "연차는 며칠 받을 수 있나요?", "exact", 1),
    ("q03", "배우자가 아이를 낳으면 휴가는 며칠인가요?", "exact", 2),
    ("q04", "재택근무를 일주일에 몇 번 할 수 있나요?", "exact", 3),
    ("q05", "월급날은 언제인가요?", "exact", 9),
    ("q06", "쉬는 날에도 급여가 나오는 날짜가 바뀌나요?", "paraphrase", 9),
    ("q07", "집에서 일할 수 있는 횟수와 승인 방법을 알려줘", "paraphrase", 3),
    ("q08", "휴가 일수는 근속 기간에 따라 어떻게 달라지나요?", "paraphrase", 1),
    ("q09", "출산한 배우자를 위한 유급 휴가를 설명해 줘", "paraphrase", 2),
    ("q10", "회사에서 책을 사면 비용을 받을 수 있나요?", "paraphrase", 12),
    ("q11", "건강검진 지원은 매년 있나요?", "paraphrase", 11),
    ("q12", "출장할 때 버스나 지하철 비용을 처리하는 법", "paraphrase", 8),
    ("q13", "육아 관련 복지 제도가 있나요?", "paraphrase", 19),
    ("q14", "김치찌개를 맛있게 끓이는 방법은?", "irrelevant", None),
    ("q15", "서울의 오늘 날씨가 궁금해요", "irrelevant", None),
    ("q16", "파이썬으로 목록을 정렬하는 법", "irrelevant", None),
    ("q17", "주말에 볼 만한 영화를 추천해 줘", "irrelevant", None),
    ("q18", "고양이는 왜 골골거리나요?", "irrelevant", None),
    ("q19", "비행기 표를 싸게 사는 요령", "irrelevant", None),
    ("q20", "커피 원두를 보관하는 방법", "irrelevant", None),
    ("q21", "집에서 화분을 키우는 방법", "irrelevant", None),
]


def synthetic_candidates() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for qid, query, qtype, relevant_index in QUERIES:
        for index, (title, text) in enumerate(SYNTHETIC_DOCUMENTS):
            if relevant_index is None:
                label = "irrelevant"
            elif index == relevant_index:
                label = "relevant"
            elif index in {max(0, relevant_index - 1), min(len(SYNTHETIC_DOCUMENTS) - 1, relevant_index + 1)}:
                label = "partial"
            else:
                label = "irrelevant"
            # Stable, synthetic distances make the baseline reproducible without an embedder.
            distance = 0.64 if label == "relevant" else 0.79 if label == "partial" else 0.96
            if label == "irrelevant" and qtype == "irrelevant" and index == 0:
                distance = 0.985
            rows.append({"query_id": qid, "query": query, "chunk_id": f"c{index+1:02d}", "title": title,
                         "text": text, "distance": distance, "bm25_hit": label != "irrelevant" or (index == 0 and qtype == "irrelevant"),
                         "relevance_label": label, "query_type": qtype})
    return rows


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def build_synthetic_embedding(text: str, dimensions: int = 32) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [digest[i % len(digest)] / 255.0 for i in range(dimensions)]
