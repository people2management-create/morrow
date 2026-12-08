from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any

from evals.llm_client import EvalRequestError, OpenAICompatibleClient
from evals.scoring import score_case

GOLDEN = Path(__file__).with_name("golden")
CSV_FIELDS = ("id", "category", "model", "provider", "correct", "passed", "reason", "latency_ms")


def load_cases(path: Path | None = None) -> list[dict[str, Any]]:
    source = path or (GOLDEN / "core.jsonl")
    cases: list[dict[str, Any]] = []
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
) -> list[dict[str, Any]]:
    if provider not in {"fake", "openai"}:
        raise ValueError("provider는 fake 또는 openai여야 합니다")
    if provider == "openai" and client is None:
        raise ValueError("openai provider에는 설정된 클라이언트가 필요합니다")

    rows: list[dict[str, Any]] = []
    for case in cases:
        started = time.perf_counter()
        answer = ""
        tool_calls: list[dict[str, Any]] = []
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

        if error_reason is None:
            passed, reason = score_case(case, answer, tool_calls=tool_calls)
        else:
            passed, reason = False, error_reason
        rows.append(
            {
                "id": case.get("id", ""),
                "category": case.get("category", ""),
                "model": model,
                "provider": provider,
                "correct": int(passed),
                "passed": passed,
                "reason": reason,
                "latency_ms": elapsed_ms,
            }
        )
    return rows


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
    args = parser.parse_args(argv)

    client: OpenAICompatibleClient | None = None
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

    try:
        cases = load_cases(args.golden)
        rows = run(model, cases, provider=args.provider, client=client)
        output = args.csv or Path("eval-results.csv")
        _write_csv(output, rows)
    finally:
        if client is not None:
            client.close()

    passed = sum(bool(row["passed"]) for row in rows)
    accuracy = passed / len(rows) if rows else 0.0
    print(f"cases={len(rows)} passed={passed} accuracy={accuracy:.3f}")
    print(f"CSV: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
