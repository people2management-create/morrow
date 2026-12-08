from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evals.judge_bench.datasets import (
    DEFAULT_CORPUS_DIR,
    DEFAULT_OUTPUT,
    DEFAULT_QUERIES,
    DEFAULT_SAMPLE_CANDIDATES,
    build_candidates,
    load_candidates,
    read_json,
    write_json,
)
from evals.judge_bench.metrics import evaluate_run, score_coverage
from evals.judge_bench.providers import run_rerank_preflight, run_selected
from evals.judge_bench.report import render_report
from evals.judge_bench.rerank_eval import DEFAULT_K, render_report as render_rerank_report, run_reranker_eval

PROVIDERS = {"distance", "systemone", "rerank", "llm_yesno"}
DEFAULT_RESULTS = Path("evals/judge_bench/out/results.json")
DEFAULT_REPORT = Path("evals/judge_bench/out/report.md")
DEFAULT_RERANK_RESULTS = Path("evals/judge_bench/out/reranker-eval.json")
DEFAULT_RERANK_REPORT = Path("evals/judge_bench/out/reranker-eval.md")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals.judge_bench",
        description="검색 후보 판단기를 오프라인·재현 가능하게 비교하는 J1 벤치마크 하네스",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build", help="코퍼스와 질문으로 임시 DB 기반 후보 JSONL 생성")
    build_parser.add_argument("--corpus-dir", default=str(DEFAULT_CORPUS_DIR), help="TXT/PDF 코퍼스 디렉터리")
    build_parser.add_argument("--queries", default=str(DEFAULT_QUERIES), help="질의·라벨 JSONL")
    build_parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="후보 JSONL 출력 경로")
    build_parser.add_argument("--top-k", type=int, default=6, help="질의당 후보 수 (기본 6)")

    run_parser = subparsers.add_parser("run", help="거리 기준선 및 설정된 제공자 실행")
    run_parser.add_argument("--candidates", default=str(DEFAULT_SAMPLE_CANDIDATES), help="후보 JSONL")
    run_parser.add_argument("--providers", default="distance,systemone,rerank,llm_yesno", help="쉼표 구분 제공자")
    run_parser.add_argument("--output", default=str(DEFAULT_RESULTS), help="결과 JSON 출력 경로")
    run_parser.add_argument("--require", action="store_true", help="선택 제공자 미설정·오류 시 종료 코드 1")

    report_parser = subparsers.add_parser("report", help="임계값 스윕 지표와 결정 참고표 작성")
    report_parser.add_argument("--results", default=str(DEFAULT_RESULTS), help="run 결과 JSON")
    report_parser.add_argument("--candidates", default=str(DEFAULT_SAMPLE_CANDIDATES), help="평가 라벨이 포함된 후보 JSONL")
    report_parser.add_argument("--output", default=str(DEFAULT_REPORT), help="Markdown 보고서 출력 경로")

    preflight_parser = subparsers.add_parser("preflight", help="리랭커 API를 합성 요청 1회로 읽기 전용 점검")
    preflight_parser.set_defaults(command="preflight")

    rerank_parser = subparsers.add_parser("rerank-eval", help="동일 후보 파일로 거리·Clef 청크별·리랭커 비교")
    rerank_parser.add_argument("--candidates", default=str(DEFAULT_SAMPLE_CANDIDATES), help="평가 라벨이 포함된 후보 JSONL")
    rerank_parser.add_argument("--k", type=int, default=DEFAULT_K, help=f"평가 순위 깊이 (기본 {DEFAULT_K})")
    rerank_parser.add_argument("--output", default=str(DEFAULT_RERANK_REPORT), help="Markdown 보고서 경로")
    rerank_parser.add_argument("--results", default=str(DEFAULT_RERANK_RESULTS), help="비교 결과 JSON 경로")
    return parser


def _parse_provider_list(value: str) -> list[str]:
    names = [part.strip() for part in value.split(",") if part.strip()]
    if not names:
        raise ValueError("providers 목록이 비어 있습니다")
    unknown = sorted(set(names) - PROVIDERS)
    if unknown:
        raise ValueError(f"알 수 없는 provider: {', '.join(unknown)}")
    if len(names) != len(set(names)):
        raise ValueError("providers에 중복 항목이 있습니다")
    return names


def _candidate_manifest(path: str | Path, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    source = Path(path)
    return {
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "candidate_count": len(candidates),
        "query_count": len({str(row["query_id"]) for row in candidates}),
    }


def _run(args: argparse.Namespace) -> int:
    candidates = load_candidates(args.candidates)
    manifest = _candidate_manifest(args.candidates, candidates)
    provider_names = _parse_provider_list(args.providers)
    runs = run_selected(candidates, provider_names, dict(__import__("os").environ))
    for run in runs:
        run["coverage"] = score_coverage(candidates, run)
    payload = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "candidate_file": Path(args.candidates).name,
        "candidate_count": len(candidates),
        "candidate_manifest": manifest,
        "distance_kind": next((row.get("distance_kind", "unknown") for row in candidates), "unknown"),
        "requested_providers": provider_names,
        "runs": runs,
    }
    write_json(args.output, payload)
    for run in runs:
        status = run["status"]
        if status == "skipped":
            detail = run.get("skip_reason", "필요한 환경변수 없음")
            print(f"{run['name']}: 건너뜀(env 없음: {detail})")
        else:
            detail = f"오류 {run.get('errors', 0)} · 타임아웃 {run.get('timeouts', 0)}"
            print(f"{run['name']}: 실행 ({detail})")
    print(f"결과 저장: {args.output}")
    if args.require and any(
        run.get("status") != "ok" or run.get("errors", 0) or run.get("timeouts", 0)
        or not run.get("coverage", {}).get("complete", False)
        for run in runs
    ):
        return 1
    return 0


def _build(args: argparse.Namespace) -> int:
    summary = build_candidates(
        corpus_dir=args.corpus_dir,
        queries_path=args.queries,
        output_path=args.output,
        top_k=args.top_k,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _report(args: argparse.Namespace) -> int:
    candidates = load_candidates(args.candidates)
    results = read_json(args.results)
    manifest = results.get("candidate_manifest")
    if not isinstance(manifest, dict):
        raise ValueError("결과 JSON에 candidate_manifest가 없습니다. 후보 파일로 run을 다시 실행하세요")
    if manifest != _candidate_manifest(args.candidates, candidates):
        raise ValueError("run 결과와 후보 JSONL의 지문 또는 크기가 다릅니다")
    runs = results.get("runs")
    if not isinstance(runs, list):
        raise ValueError("결과 JSON에 runs 배열이 없습니다")
    evaluated = [evaluate_run(candidates, run) for run in runs if isinstance(run, dict)]
    markdown = render_report(
        candidates=candidates,
        results=results,
        evaluations=evaluated,
    )
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    print(f"\n보고서 저장: {destination}", file=sys.stderr)
    return 0


def _preflight() -> int:
    result = run_rerank_preflight(dict(os.environ))
    print(f"리랭커 사전 점검: {result['message']}")
    if result.get("latency_ms") is not None:
        print(f"요청 지연: {result['latency_ms']:.3f} ms")
    return 1 if result["status"] == "error" else 0


def _reranker_eval(args: argparse.Namespace) -> int:
    if args.k < 1:
        raise ValueError("--k는 1 이상이어야 합니다")
    candidates = load_candidates(args.candidates)
    report = run_reranker_eval(candidates, dict(os.environ), k=args.k)
    markdown = render_rerank_report(report)
    payload = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "candidate_manifest": _candidate_manifest(args.candidates, candidates),
        "report": report,
    }
    write_json(args.results, payload)
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    print(f"\n보고서 저장: {destination}", file=sys.stderr)
    print(f"결과 저장: {args.results}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            return _build(args)
        if args.command == "run":
            return _run(args)
        if args.command == "report":
            return _report(args)
        if args.command == "preflight":
            return _preflight()
        if args.command == "rerank-eval":
            return _reranker_eval(args)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    return 2
