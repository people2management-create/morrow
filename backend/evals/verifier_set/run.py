from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from app.services.verifier import (
    JudgeVerifier,
    VerifyEvidence,
    VerifyRequest,
    VerifyResult,
    Verifier,
    normalize_verify_result,
)
from evals.verifier_set.dataset import load_cases
from evals.verifier_set.score import prediction_label, score_cases

_TOKEN_RE = re.compile(r"v\d+(?:\.\d+)+|\d{4}-\d{1,2}-\d{1,2}|[가-힣A-Za-z]+|\d+(?:\.\d+)?", re.IGNORECASE)
_DATE_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
_VERSION_RE = re.compile(r"v\d+(?:\.\d+)+", re.IGNORECASE)
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?\s*(?:일|원|회|명|개월|개|단계|시간|시|분|건|%)?")
_STOP_WORDS = {
    "그리고", "그러나", "그런", "것", "내용", "정보", "자료", "근거", "합성",
    "이다", "입니다", "있다", "있습니다", "한다", "합니다", "한다면", "따라",
    "은", "는", "이", "가", "을", "를", "에", "에서", "으로", "와", "과",
    "및", "만", "더", "각", "모든", "대한", "관련", "확인", "기록", "정해진",
}
_OPPOSITE_PAIRS = (
    ("허용", "금지"),
    ("가능", "불가"),
    ("가능", "불가능"),
    ("공개", "비공개"),
    ("내부", "외부 전용"),
    ("초록", "파랑"),
    ("확정", "미확정"),
    ("백업", "백업하지"),
)


def _tokens(text: str) -> set[str]:
    return {
        token.lower()
        for token in _TOKEN_RE.findall(text)
        if len(token) > 1 and token.lower() not in _STOP_WORDS
    }


def _values(text: str) -> set[str]:
    values: set[str] = set(_DATE_RE.findall(text))
    values.update(_VERSION_RE.findall(text))
    without_dates_versions = _VERSION_RE.sub(" ", _DATE_RE.sub(" ", text))
    values.update(value.replace(" ", "") for value in _NUMBER_RE.findall(without_dates_versions) if value.strip())
    return values


class KeywordOverlapVerifier:
    """Deterministic offline baseline using only simple lexical overlap rules."""

    def __init__(self) -> None:
        self._adapter = JudgeVerifier(caller=self._judge, timeout_seconds=1.0)

    def verify(self, request: VerifyRequest) -> VerifyResult:
        return self._adapter.verify(request)

    @staticmethod
    def _judge(request: VerifyRequest) -> dict[str, Any]:
        answer = request.answer
        evidence = "\n".join(item.text for item in request.evidence)
        answer_values = _values(answer)
        evidence_values = _values(evidence)
        if answer_values and evidence_values and answer_values.isdisjoint(evidence_values):
            return {
                "status": "unsupported",
                "score": 1.0,
                "reason_code": "contradiction",
                "note": "합성 평가용 규칙 판정: 숫자·날짜 값 불일치",
            }

        for left, right in _OPPOSITE_PAIRS:
            if (left in evidence and right in answer) or (right in evidence and left in answer):
                return {
                    "status": "unsupported",
                    "score": 1.0,
                    "reason_code": "contradiction",
                    "note": "합성 평가용 규칙 판정: 반대 표현",
                }

        answer_terms = _tokens(answer)
        evidence_terms = _tokens(evidence)
        overlap = answer_terms & evidence_terms
        ratio = len(overlap) / len(answer_terms) if answer_terms else 0.0
        if ratio >= 0.8:
            status, reason = "supported", "supported_by_keyword_overlap"
        elif overlap:
            status, reason = "partial", "partial_keyword_overlap"
        else:
            status, reason = "unsupported", "missing_keyword_overlap"
        return {
            "status": status,
            "score": round(ratio, 4),
            "reason_code": reason,
            "note": "합성 평가용 키워드 중첩 기준이며 사실 판단기가 아님",
        }


class _SkippedVerifier:
    def verify(self, request: VerifyRequest) -> VerifyResult:
        del request
        return VerifyResult(status="skipped", reason_code="not_configured")


def load_env_verifier() -> Verifier | None:
    """Load an explicitly configured adapter factory; never contacts a service itself.

    VERIFIER_SET_ADAPTER must be ``python.module:factory``. The factory is
    provided by the operator's environment and returns an object implementing
    ``verify(VerifyRequest) -> VerifyResult``. No adapter or endpoint is shipped.
    """
    spec = os.environ.get("VERIFIER_SET_ADAPTER", "").strip()
    if not spec:
        return None
    module_name, separator, factory_name = spec.partition(":")
    if not separator or not module_name.strip() or not factory_name.strip():
        raise ValueError("VERIFIER_SET_ADAPTER must use python.module:factory form")
    module = importlib.import_module(module_name.strip())
    factory = getattr(module, factory_name.strip(), None)
    if not callable(factory):
        raise ValueError("VERIFIER_SET_ADAPTER factory is not callable")
    verifier = factory()
    if not callable(getattr(verifier, "verify", None)):
        raise TypeError("configured adapter must implement verify(request)")
    return verifier


def run_cases(cases: list[dict[str, Any]], verifier: Verifier) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    predictions: dict[str, str] = {}
    for case in cases:
        request = VerifyRequest(
            question=case["question"],
            answer=case["answer"],
            evidence=tuple(
                VerifyEvidence(source_id=chunk["id"], kind="document", text=chunk["text"])
                for chunk in case["evidence"]
            ),
        )
        started = time.perf_counter()
        try:
            result = normalize_verify_result(verifier.verify(request))
        except Exception:
            result = VerifyResult(status="skipped", reason_code="verifier_error")
        elapsed_ms = (time.perf_counter() - started) * 1000
        predicted = prediction_label(result)
        predictions[case["id"]] = predicted
        rows.append(
            {
                "id": case["id"],
                "gold": case["label"],
                "prediction": predicted,
                "reason_code": result.reason_code,
                "score": result.score,
                "latency_ms": round(elapsed_ms, 3),
            }
        )
    return {
        "case_count": len(cases),
        "metrics": score_cases(cases, predictions),
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="합성 답변 검증 라벨 데이터셋 오프라인 평가")
    parser.add_argument("--judge", choices=("fake", "env"), help="판정기 선택 (env는 명시적 어댑터만 사용)")
    parser.add_argument("--mode", choices=("fake", "env"), default=None, help=argparse.SUPPRESS)
    parser.add_argument("--cases", type=Path, help="JSONL 데이터셋 경로")
    parser.add_argument("--output", type=Path, help="결과 JSON 저장 경로(생략하면 stdout)")
    args = parser.parse_args(argv)
    if args.judge is not None and args.mode is not None and args.judge != args.mode:
        parser.error("--judge와 --mode를 함께 쓸 때는 같은 값을 지정해야 합니다")
    judge_mode = args.judge or args.mode or "fake"

    cases = load_cases(args.cases)
    verifier: Verifier
    if judge_mode == "fake":
        verifier = KeywordOverlapVerifier()
    else:
        verifier = load_env_verifier() or _SkippedVerifier()

    report = run_cases(cases, verifier)
    report["mode"] = judge_mode
    report["adapter_configured"] = judge_mode == "fake" or os.environ.get("VERIFIER_SET_ADAPTER", "").strip() != ""
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
