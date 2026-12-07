from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .data import read_jsonl, synthetic_candidates, write_jsonl
from .metrics import decision_table, summarize
from .providers import ProviderResult, ProviderUnavailable, distance_provider, llm_yesno_provider, rerank_provider, systemone_provider

DEFAULT_DIR = Path(__file__).parent
DEFAULT_OUT = DEFAULT_DIR / "out"


def _load_candidates(path: str | None) -> list[dict[str, Any]]:
    return read_jsonl(Path(path)) if path else synthetic_candidates()


def cmd_build(args: argparse.Namespace) -> int:
    out = Path(args.output) if args.output else DEFAULT_DIR / "candidates.sample.jsonl"
    # Corpus/query inputs are accepted for reproducibility; the checked-in default is fully synthetic.
    if args.candidates:
        rows = read_jsonl(Path(args.candidates))
    else:
        rows = synthetic_candidates()
    write_jsonl(out, rows)
    print(json.dumps({"written": str(out), "rows": len(rows), "distance_mode": "합성 거리"}, ensure_ascii=False))
    return 0


def _run_one(name: str, rows: list[dict[str, Any]], args: argparse.Namespace) -> ProviderResult:
    if name == "distance":
        return distance_provider(rows, threshold=args.threshold)
    if name == "systemone_batch":
        return systemone_provider(rows, batch=True, require=args.require)
    if name == "systemone_individual":
        return systemone_provider(rows, batch=False, require=args.require)
    if name == "rerank":
        return rerank_provider(rows, require=args.require)
    if name == "llm_yesno":
        return llm_yesno_provider(rows, require=args.require)
    raise ValueError(f"unknown provider: {name}")


def cmd_run(args: argparse.Namespace) -> int:
    rows = _load_candidates(args.candidates)
    names = [name.strip() for name in args.providers.split(",") if name.strip()]
    summaries: dict[str, dict[str, Any]] = {}
    payload: dict[str, Any] = {"synthetic": not bool(args.candidates), "providers": {}}
    for name in names:
        try:
            result = _run_one(name, rows, args)
        except ProviderUnavailable as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if result.skipped:
            payload["providers"][result.provider] = {"status": result.message}
            print(f"{result.provider}: {result.message}")
            continue
        summary = summarize(result.rows, result.latency_ms, result.errors)
        summaries[result.provider] = summary
        payload["providers"][result.provider] = {"summary": summary, "rows": result.rows}
        print(f"{result.provider}: recall={summary['relevant_recall']:.3f} irrelevant_queries={summary['irrelevant_query_leakage']} p95={summary['latency_p95_ms']:.2f}ms")
    payload["decision_table"] = decision_table(summaries)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.results).read_text(encoding="utf-8"))
    print("provider | 13/13 | irrelevant query leakage | p95 ms | recommended")
    print("--- | --- | ---: | ---: | ---")
    for row in payload.get("decision_table", []):
        print(f"{row['provider']} | {'yes' if row['eligible_13_of_13'] else 'no'} | {row['irrelevant_query_leakage']} | {row['latency_p95_ms']:.2f} | {'yes' if row['recommended'] else 'no'}")
    print("\n표본이 작으므로 방향 확인용 참고 결과이며, 운영 채택은 사용자 실측 후 결정합니다.")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Offline, synthetic judge-model benchmark harness")
    sub = root.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build"); build.add_argument("--corpus-dir"); build.add_argument("--queries"); build.add_argument("--candidates"); build.add_argument("--output"); build.set_defaults(func=cmd_build)
    run = sub.add_parser("run"); run.add_argument("--candidates"); run.add_argument("--providers", default="distance"); run.add_argument("--threshold", type=float, default=1.0); run.add_argument("--output"); run.add_argument("--require", action="store_true"); run.set_defaults(func=cmd_run)
    report = sub.add_parser("report"); report.add_argument("--results", required=True); report.set_defaults(func=cmd_report)
    return root


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    return int(arguments.func(arguments))
