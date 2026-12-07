from __future__ import annotations
import argparse
import csv
import json
import time
from pathlib import Path

GOLDEN = Path(__file__).with_name("golden")

def load_cases(path: Path | None = None) -> list[dict]:
    source = path or (GOLDEN / "core.jsonl")
    return [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]

def fake_llm(case: dict) -> str:
    # Deterministic CI provider; it never contacts a model or external service.
    return case["expected"]

def run(model: str, cases: list[dict]) -> list[dict]:
    rows = []
    for case in cases:
        answer = fake_llm(case)
        rows.append({"id": case["id"], "category": case["category"], "model": model,
                     "correct": int(answer == case["expected"]),
                     "latency_ms": 0.0})
    return rows

def main() -> int:
    parser = argparse.ArgumentParser(description="오프라인 합성 골든셋 평가 하네스")
    parser.add_argument("--model", required=True)
    parser.add_argument("--golden", type=Path)
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    rows = run(args.model, load_cases(args.golden))
    output = args.csv or Path("eval-results.csv")
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader(); writer.writerows(rows)
    score = sum(row["correct"] for row in rows) / len(rows) if rows else 0
    print(f"model={args.model} cases={len(rows)} accuracy={score:.3f} (합성 fake LLM, 외부 호출 없음)")
    print(f"CSV: {output}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
