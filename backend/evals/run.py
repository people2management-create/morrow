from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any

from evals.llm_client import (
    EvalClientConfigError,
    EvalJudgeClient,
    EvalRequestError,
    OpenAICompatibleClient,
)
from evals.scoring import score_case, score_judge_result, score_rubric

GOLDEN = Path(__file__).with_name("golden")
CSV_FIELDS = (
    "id",
    "category",
    "model",
    "provider",
    "scorer",
    "correct",
    "passed",
    "reason",
    "latency_ms",
    "judge_latency_ms",
    "keyword_passed",
    "rubric_passed",
    "judge_passed",
)


def load_cases(path: Path | None = None) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    sources = [path] if path is not None else [GOLDEN / "core.jsonl", GOLDEN / "extended.jsonl"]
    for source in sources:
        for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"잘못된 JSONL ({source.name}:{line_number})") from exc
            if not isinstance(case, dict):
                raise ValueError(f"평가 케이스는 객체여야 합니다 ({source.name}:{line_number})")
            cases.append(case)
    return cases


def fake_llm(case: dict[str, Any]) -> str:
    # Deterministic CI provider; it never contacts a model or external service.
    return str(case["expected"])


def run(
    model: str,
    cases: list[dict[str, Any]],
    *,
    provider: str = "fake",
    client: OpenAICompatibleClient | None = None,
    scorer: str = "keyword",
    judge_client: EvalJudgeClient | None = None,
) -> list[dict[str, Any]]:
    if provider not in {"fake", "openai"}:
        raise ValueError("provider는 fake 또는 openai여야 합니다")
    if scorer not in {"keyword", "rubric", "judge"}:
        raise ValueError("scorer는 keyword, rubric 또는 judge여야 합니다")
    if provider == "openai" and client is None:
        raise ValueError("openai provider에는 설정된 클라이언트가 필요합니다")

    rows: list[dict[str, Any]] = []
    for case in cases:
        started = time.perf_counter()
        answer = ""
        error_reason: str | None = None
        try:
            if provider == "fake":
                answer = fake_llm(case)
            else:
                assert client is not None
                answer = client.complete(str(case["question"]))
        except EvalRequestError as exc:
            error_reason = str(exc)
        except Exception as exc:  # isolate a malformed case/provider failure to its row
            # Do not serialize arbitrary exception text: HTTP errors may contain credentials or URLs.
            error_reason = f"요청 실패 ({type(exc).__name__})"
        elapsed_ms = 0.0 if provider == "fake" else round((time.perf_counter() - started) * 1000, 2)

        keyword_passed, keyword_reason = score_case(case, answer, tool_calls=None)
        rubric_passed, rubric_reason = score_rubric(case, answer)
        judge_passed: bool | None = None
        judge_reason = "판정 모델 미설정 (건너뜀)"
        judge_latency_ms: float | None = None
        if scorer == "judge" and error_reason is None and judge_client is not None:
            judge_started = time.perf_counter()
            try:
                rubric = case.get("rubric")
                if not isinstance(rubric, dict):
                    raise EvalRequestError("판정 루브릭 형식이 올바르지 않습니다")
                votes = judge_client.score(case, answer)
                judge_passed, judge_reason = score_judge_result(rubric, votes)
            except EvalRequestError as exc:
                judge_passed, judge_reason = False, str(exc)
            except Exception as exc:
                # Do not serialize arbitrary exception text: it may contain prompts or URLs.
                judge_passed, judge_reason = False, f"판정 실패 ({type(exc).__name__})"
            judge_latency_ms = round((time.perf_counter() - judge_started) * 1000, 2)

        if error_reason is not None:
            selected_passed: bool | None = False
            reason = error_reason
        elif scorer == "keyword":
            selected_passed, reason = keyword_passed, keyword_reason
        elif scorer == "rubric":
            selected_passed, reason = rubric_passed, rubric_reason
        elif judge_client is None:
            selected_passed, reason = None, "판정 모델 미설정 (건너뜀)"
        else:
            selected_passed, reason = judge_passed, judge_reason

        rows.append(
            {
                "id": case.get("id", ""),
                "category": case.get("category", ""),
                "model": model,
                "provider": provider,
                "scorer": scorer,
                "correct": int(selected_passed) if selected_passed is not None else "",
                "passed": selected_passed,
                "reason": reason,
                "latency_ms": elapsed_ms,
                "judge_latency_ms": judge_latency_ms if judge_latency_ms is not None else "",
                "keyword_passed": keyword_passed,
                "rubric_passed": rubric_passed,
                "judge_passed": judge_passed if scorer == "judge" else "",
            }
        )
    return rows


def _accuracy(rows: list[dict[str, Any]], field: str) -> tuple[int, int, str]:
    values = [row[field] for row in rows if isinstance(row.get(field), bool)]
    passed = sum(values)
    ratio = f"{passed / len(values):.3f}" if values else "N/A"
    return passed, len(values), ratio


def _print_summary(rows: list[dict[str, Any]], scorer: str) -> None:
    passed, scored, accuracy = _accuracy(rows, "passed")
    skipped = len(rows) - scored
    print(f"scorer={scorer} cases={len(rows)} passed={passed} skipped={skipped} accuracy={accuracy}")

    pair_matches = 0
    pair_count = 0
    for row in rows:
        values = [
            row.get(field)
            for field in ("keyword_passed", "rubric_passed", "judge_passed")
            if isinstance(row.get(field), bool)
        ]
        for index, left in enumerate(values):
            for right in values[index + 1 :]:
                pair_count += 1
                pair_matches += left == right
    agreement = f"{pair_matches / pair_count:.3f}" if pair_count else "N/A"
    print(f"채점기 간 쌍별 일치율={agreement} ({pair_matches}/{pair_count})")
    print("범주별 점수: category | n | keyword | rubric | judge")
    categories = sorted({str(row.get("category", "")) for row in rows})
    for category in categories:
        category_rows = [row for row in rows if str(row.get("category", "")) == category]
        scores = []
        for field in ("keyword_passed", "rubric_passed", "judge_passed"):
            _, count, ratio = _accuracy(category_rows, field)
            scores.append(ratio if count else "N/A")
        print(f"{category} | {len(category_rows)} | " + " | ".join(scores))


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="합성 골든셋 평가 하네스")
    parser.add_argument("--provider", choices=("fake", "openai"), default="fake")
    parser.add_argument("--model", help="fake 결과 라벨(미지정 시 fake)")
    parser.add_argument("--golden", type=Path)
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--scorer", choices=("keyword", "rubric", "judge"), default="keyword")
    args = parser.parse_args(argv)

    client: OpenAICompatibleClient | None = None
    judge_client: EvalJudgeClient | None = None
    if args.provider == "openai":
        try:
            client = OpenAICompatibleClient.from_env()
        except EvalClientConfigError as exc:
            parser.error(str(exc))
        model = client.model
        print(f"[REAL: model={model}]")
    else:
        model = args.model or "fake"
        print("[FAKE: 정확도 의미 없음]")

    if args.scorer == "judge":
        try:
            judge_client = EvalJudgeClient.from_env()
        except EvalClientConfigError as exc:
            parser.error(str(exc))
        if judge_client is None:
            print("[JUDGE: 설정 없음, 판정 생략]")
        else:
            print(f"[JUDGE: kind={judge_client.kind} model={judge_client.model}]")

    try:
        cases = load_cases(args.golden)
        rows = run(
            model,
            cases,
            provider=args.provider,
            client=client,
            scorer=args.scorer,
            judge_client=judge_client,
        )
        output = args.csv or Path("eval-results.csv")
        _write_csv(output, rows)
    finally:
        if client is not None:
            client.close()
        if judge_client is not None:
            judge_client.close()

    _print_summary(rows, args.scorer)
    print(f"CSV: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
