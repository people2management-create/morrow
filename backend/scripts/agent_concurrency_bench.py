#!/usr/bin/env python3
"""Measure read-tool concurrency with a fixed, synthetic workload.

The default mode uses an in-process fake model transport and never makes a
network request. Real-model measurements require an explicit ``--live`` flag
and an operator-provided OpenAI-compatible endpoint in the environment.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeAlias
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ConfigDict, Field

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import agent_loop  # noqa: E402
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult  # noqa: E402

CONCURRENCY_LEVELS = (1, 3, 6)
FIXED_TOOLS: tuple[tuple[str, str, float], ...] = (
    ("slow_a", "a", 0.3),
    ("slow_b", "b", 0.5),
    ("slow_c", "c", 0.7),
    ("slow_d", "d", 0.5),
    ("slow_e", "e", 0.3),
    ("slow_f", "f", 0.7),
)
EXPECTED_CALL_COUNT = len(FIXED_TOOLS)
FAILURE_TOOL = "slow_c"
FailureMode = Literal["error", "timeout"] | None
Invocation: TypeAlias = tuple[str, str]


class FixedReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    marker: str = Field(min_length=1, max_length=8)


@dataclass(frozen=True)
class RunMetrics:
    wall_seconds: float
    model_seconds: float
    tool_seconds: float
    result_order: tuple[Invocation, ...]
    statuses: tuple[tuple[Invocation, str], ...]
    invalid_reason: str | None = None


@dataclass(frozen=True)
class Summary:
    concurrency: int
    valid_runs: int
    required_runs: int
    attempts: int
    invalid_attempts: int
    invalid_reasons: tuple[str, ...]
    wall_median: float | None
    wall_min: float | None
    wall_max: float | None
    model_median: float | None
    model_min: float | None
    model_max: float | None
    tool_sum_median: float | None
    tool_sum_min: float | None
    tool_sum_max: float | None
    calls_median: float | None
    errors_median: float | None
    result_order: tuple[Invocation, ...]
    order_stable: bool


class TimingTransport(httpx.BaseTransport):
    """Wrap a transport and retain only elapsed request time, not request data."""

    def __init__(self, inner: httpx.BaseTransport, timings: list[float]) -> None:
        self._inner = inner
        self._timings = timings

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        started = time.perf_counter()
        try:
            return self._inner.handle_request(request)
        finally:
            self._timings.append(time.perf_counter() - started)

    def close(self) -> None:
        self._inner.close()


def _normalize_arguments(raw: Any) -> str:
    """Return stable JSON for comparison; object key order and call IDs do not matter."""
    value = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = {"_invalid": raw}
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _expected_invocations() -> tuple[Invocation, ...]:
    return tuple(
        (name, _normalize_arguments({"marker": marker}))
        for name, marker, _delay in FIXED_TOOLS
    )


def _tool_signature(event: dict[str, Any]) -> Invocation:
    """Build the comparison key from tool name and normalized arguments only."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    record = event.get("record") if isinstance(event.get("record"), dict) else {}
    name = str(record.get("tool") or data.get("name") or "")
    arguments = record.get("args_json", data.get("arguments", {}))
    return name, _normalize_arguments(arguments)


def _result_order(
    events: list[dict[str, Any]],
    captured_arguments: dict[str, list[str]] | None = None,
) -> tuple[Invocation, ...]:
    """Use in-memory validated args when records redact tool-specific fields."""
    remaining = {name: list(values) for name, values in (captured_arguments or {}).items()}
    signatures: list[Invocation] = []
    for event in events:
        if event.get("event") != "tool_result":
            continue
        name, recorded_arguments = _tool_signature(event)
        name_arguments = remaining.get(name, [])
        arguments = name_arguments.pop(0) if name_arguments else recorded_arguments
        signatures.append((name, arguments))
    return tuple(signatures)


def _workload_error(order: tuple[Invocation, ...]) -> str | None:
    if len(order) != EXPECTED_CALL_COUNT:
        return f"tool_count={len(order)}/{EXPECTED_CALL_COUNT}"
    if Counter(order) != Counter(_expected_invocations()):
        return "tool_set_or_arguments_mismatch"
    return None


def _tool_calls() -> list[dict[str, Any]]:
    return [
        {
            "id": f"fake-call-{name}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps({"marker": marker}),
            },
        }
        for name, marker, _delay in FIXED_TOOLS
    ]


def _registry_for(
    *,
    failure: FailureMode,
    timeout_seconds: float | None,
    captured_arguments: dict[str, list[str]],
) -> ToolRegistry:
    registry = ToolRegistry()
    for name, _marker, fixed_delay in FIXED_TOOLS:
        def run(
            _ctx: ToolContext,
            args: dict[str, Any],
            *,
            tool_name: str = name,
            tool_delay: float = fixed_delay,
        ) -> ToolResult:
            # Keep only a canonical in-memory signature; never log or persist input.
            captured_arguments.setdefault(tool_name, []).append(_normalize_arguments(args))
            delay = tool_delay
            if failure == "timeout" and timeout_seconds is not None:
                # Explicit diagnostic mode only; ordinary benchmark delays never
                # come from model arguments and stay fixed by tool name.
                if tool_name == FAILURE_TOOL:
                    delay = timeout_seconds + 0.15
                else:
                    delay = min(tool_delay, timeout_seconds / 4)
            time.sleep(delay)
            if failure == "error" and tool_name == FAILURE_TOOL:
                raise RuntimeError("synthetic read failure")
            return ToolResult(
                ok=True,
                content={"tool": tool_name},
                summary=f"Completed {tool_name}",
            )

        registry.register(
            Tool(
                name=name,
                description=(
                    f"Synthetic read-only benchmark tool {name}. Call it once with its matching marker. "
                    "The execution delay is fixed and is not an input parameter."
                ),
                parameters=FixedReadArgs.model_json_schema(),
                risk="read",
                run=run,
                input_model=FixedReadArgs,
            )
        )
    return registry


def _fake_model_transport() -> httpx.BaseTransport:
    request_count = 0
    calls = _tool_calls()

    def dispatch(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            message = {"content": "", "tool_calls": calls}
        else:
            message = {"content": "Benchmark complete."}
        return httpx.Response(
            200,
            json={"choices": [{"message": message}]},
            request=request,
        )

    return httpx.MockTransport(dispatch)


def run_once(
    *,
    concurrency: int,
    live: bool = False,
    failure: FailureMode = None,
    timeout_seconds: float | None = None,
) -> RunMetrics:
    """Run one six-tool turn and return aggregate timings and ordering."""
    if concurrency not in CONCURRENCY_LEVELS:
        raise ValueError("concurrency must be one of 1, 3, or 6")
    if failure == "timeout" and (timeout_seconds is None or timeout_seconds <= 0):
        raise ValueError("timeout_seconds must be positive for timeout diagnostics")
    if live and failure is not None:
        raise ValueError("failure injection is available only with the fake model")
    if live and not (os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL")):
        raise ValueError("--live requires OPENAI_API_BASE or OPENAI_BASE_URL to be set")

    model_timings: list[float] = []
    captured_arguments: dict[str, list[str]] = {}
    inner_transport = httpx.HTTPTransport() if live else _fake_model_transport()
    measured_transport = TimingTransport(inner_transport, model_timings)
    registry = _registry_for(
        failure=failure,
        timeout_seconds=timeout_seconds,
        captured_arguments=captured_arguments,
    )
    messages = [
        {
            "role": "user",
            "content": (
                "For this fixed synthetic benchmark, call slow_a, slow_b, slow_c, slow_d, slow_e, "
                "and slow_f exactly once each, using the matching marker a, b, c, d, e, or f. "
                "Do not add tools, repeat calls, or supply timing parameters. You may choose the "
                "call order. After all six results, reply with a short completion message."
            ),
        }
    ]
    env = {
        "AGENT_TOOL_CONCURRENCY": str(concurrency),
        "AGENT_MAX_STEPS": "3",
        "AGENT_MAX_TOOL_CALLS": str(EXPECTED_CALL_COUNT),
        "AGENT_TOOL_TIMEOUT": str(timeout_seconds if failure == "timeout" else 30),
    }
    if not live:
        env.update(
            {
                "OPENAI_API_BASE": "http://127.0.0.1/v1",
                "OPENAI_API_KEY": "",
                "OPENAI_MODEL": "n5-benchmark-fake",
            }
        )
    context = ToolContext("n5-benchmark-user", "n5-benchmark-conversation")
    patches = [
        patch.object(agent_loop, "_audit", lambda *_args, **_kwargs: None),
        patch.object(agent_loop, "_record_llm_metrics", lambda **_kwargs: None),
    ]
    timeout_patch = (
        patch.object(agent_loop, "_agent_tool_timeout", lambda: timeout_seconds)
        if failure == "timeout" and timeout_seconds is not None
        else nullcontext()
    )
    started = time.perf_counter()
    with patch.dict(os.environ, env), patches[0], patches[1], timeout_patch:
        events = list(
            agent_loop.run_agent_loop(
                messages,
                context,
                registry=registry,
                transport=measured_transport,
            )
        )
    wall_seconds = time.perf_counter() - started
    result_events = [event for event in events if event.get("event") == "tool_result"]
    result_order = _result_order(events, captured_arguments)
    statuses = tuple(
        (
            signature,
            str(
                (event.get("record") or {}).get("status")
                or (event.get("data") or {}).get("status")
                or "unknown"
            ),
        )
        for signature, event in zip(result_order, result_events)
    )
    tool_seconds = sum(
        max(0, int((event.get("record") or {}).get("duration_ms", 0) or 0))
        for event in result_events
    ) / 1000
    return RunMetrics(
        wall_seconds=wall_seconds,
        model_seconds=sum(model_timings),
        tool_seconds=tool_seconds,
        result_order=result_order,
        statuses=statuses,
        invalid_reason=_workload_error(result_order),
    )


def _range(values: list[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    return statistics.median(values), min(values), max(values)


def run_benchmark(
    *,
    repeats: int = 3,
    live: bool = False,
    failure: FailureMode = None,
    timeout_seconds: float | None = None,
    invalid_retries: int = 2,
) -> list[Summary]:
    """Run a fixed workload at concurrency 1, 3, and 6, retrying invalid samples."""
    if repeats < 1 or repeats > 20:
        raise ValueError("repeats must be between 1 and 20")
    if invalid_retries < 0 or invalid_retries > 10:
        raise ValueError("invalid_retries must be between 0 and 10")
    if live and failure is not None:
        raise ValueError("failure injection is available only with the fake model")

    runs_by_level: dict[int, list[RunMetrics]] = {}
    counts_by_level: dict[int, tuple[int, int, tuple[str, ...]]] = {}
    for concurrency in CONCURRENCY_LEVELS:
        valid_runs: list[RunMetrics] = []
        attempts = 0
        invalid_reasons: list[str] = []
        for _sample in range(repeats):
            for _retry in range(invalid_retries + 1):
                result = run_once(
                    concurrency=concurrency,
                    live=live,
                    failure=failure,
                    timeout_seconds=timeout_seconds,
                )
                attempts += 1
                if result.invalid_reason is None:
                    valid_runs.append(result)
                    break
                invalid_reasons.append(result.invalid_reason)
        runs_by_level[concurrency] = valid_runs
        counts_by_level[concurrency] = (attempts, len(invalid_reasons), tuple(invalid_reasons))

    common_reference = next(
        (
            runs[0].result_order
            for level in CONCURRENCY_LEVELS
            if (runs := runs_by_level[level])
        ),
        (),
    )
    summaries: list[Summary] = []
    for concurrency in CONCURRENCY_LEVELS:
        runs = runs_by_level[concurrency]
        attempts, invalid_attempts, invalid_reasons = counts_by_level[concurrency]
        baseline_order = runs[0].result_order if runs else ()
        wall_median, wall_min, wall_max = _range([run.wall_seconds for run in runs])
        model_median, model_min, model_max = _range([run.model_seconds for run in runs])
        tool_median, tool_min, tool_max = _range([run.tool_seconds for run in runs])
        summaries.append(
            Summary(
                concurrency=concurrency,
                valid_runs=len(runs),
                required_runs=repeats,
                attempts=attempts,
                invalid_attempts=invalid_attempts,
                invalid_reasons=invalid_reasons,
                wall_median=wall_median,
                wall_min=wall_min,
                wall_max=wall_max,
                model_median=model_median,
                model_min=model_min,
                model_max=model_max,
                tool_sum_median=tool_median,
                tool_sum_min=tool_min,
                tool_sum_max=tool_max,
                calls_median=statistics.median(len(run.statuses) for run in runs) if runs else None,
                errors_median=(
                    statistics.median(
                        sum(status != "ok" for _invocation, status in run.statuses)
                        for run in runs
                    )
                    if runs
                    else None
                ),
                result_order=baseline_order,
                order_stable=bool(runs)
                and all(run.result_order == baseline_order for run in runs)
                and baseline_order == common_reference
                and (live or baseline_order == _expected_invocations()),
            )
        )
    return summaries


def _format_range(median: float | None, minimum: float | None, maximum: float | None) -> str:
    if median is None or minimum is None or maximum is None:
        return "—"
    return f"{median:.3f} / {minimum:.3f} / {maximum:.3f}"


def _gain_diagnosis(summaries: list[Summary]) -> str:
    by_concurrency = {row.concurrency: row for row in summaries}
    serial = by_concurrency.get(1)
    parallel = by_concurrency.get(6)
    if (
        serial is None
        or parallel is None
        or serial.valid_runs < serial.required_runs
        or parallel.valid_runs < parallel.required_runs
        or serial.wall_median is None
        or parallel.wall_median is None
    ):
        return "모델 변동에 이득이 묻히는지 판정 불가: 1 또는 6 동시성의 유효 시행이 부족합니다."
    gain = serial.wall_median - parallel.wall_median
    model_bounds = [
        value
        for row in summaries
        for value in (row.model_min, row.model_max)
        if value is not None
    ]
    model_range = max(model_bounds) - min(model_bounds) if model_bounds else 0.0
    if gain <= 0:
        return f"1→6 벽시계 이득이 관측되지 않았습니다 ({gain:.3f}s)."
    if model_range >= gain:
        return (
            f"모델 시간 변동폭 {model_range:.3f}s가 1→6 벽시계 이득 {gain:.3f}s 이상이라 "
            "이득이 모델 변동에 묻힐 수 있습니다."
        )
    return (
        f"모델 시간 변동폭 {model_range:.3f}s가 1→6 벽시계 이득 {gain:.3f}s보다 작아 "
        "이번 표본에서는 이득이 모델 변동에 묻히지 않았습니다."
    )


def render_table(summaries: list[Summary]) -> str:
    fixed = ", ".join(f"{name}={delay:g}s" for name, _marker, delay in FIXED_TOOLS)
    lines = [
        f"고정 도구 지연: {fixed} (합계 {sum(delay for _, _, delay in FIXED_TOOLS):.1f}s)",
        "| 동시성 | 유효/요구 | 시행/무효 | 모델 중앙값/최소/최대(s) | 도구 합 중앙값/최소/최대(s) | 벽시계 중앙값/최소/최대(s) | 호출/오류 수 | 결과 순서 |",
        "|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in summaries:
        order = " → ".join(name for name, _arguments in row.result_order) or "없음"
        if not row.valid_runs:
            order = "무효 (재시도 소진)"
        elif not row.order_stable:
            order = f"불안정 ({order})"
        calls_errors = (
            f"{row.calls_median:g}/{row.errors_median:g}"
            if row.calls_median is not None and row.errors_median is not None
            else "—"
        )
        lines.append(
            f"| {row.concurrency} | {row.valid_runs}/{row.required_runs} | "
            f"{row.attempts}/{row.invalid_attempts} | "
            f"{_format_range(row.model_median, row.model_min, row.model_max)} | "
            f"{_format_range(row.tool_sum_median, row.tool_sum_min, row.tool_sum_max)} | "
            f"{_format_range(row.wall_median, row.wall_min, row.wall_max)} | "
            f"{calls_errors} | {order} |"
        )
        if row.invalid_reasons:
            reason_counts = Counter(row.invalid_reasons)
            details = ", ".join(f"{reason}×{count}" for reason, count in sorted(reason_counts.items()))
            lines.append(f"  - 무효 시행 사유(재시도 포함): {details}")
    lines.append(_gain_diagnosis(summaries))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        help="use the configured real model endpoint (OPENAI_API_BASE or OPENAI_BASE_URL)",
    )
    parser.add_argument("--repeats", type=int, default=3, help="valid runs per concurrency level (1-20)")
    parser.add_argument(
        "--invalid-retries",
        type=int,
        default=2,
        help="retries for a sample that does not contain the fixed six-call workload (0-10)",
    )
    parser.add_argument(
        "--inject-failure",
        choices=("error", "timeout"),
        help="fake-mode diagnostic: isolate one synthetic read error or timeout",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=0.1,
        help="synthetic timeout threshold when --inject-failure=timeout",
    )
    args = parser.parse_args(argv)
    if args.live and args.inject_failure:
        parser.error("--inject-failure is available only without --live")
    if args.inject_failure == "timeout" and args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be positive")
    try:
        summaries = run_benchmark(
            repeats=args.repeats,
            live=args.live,
            failure=args.inject_failure,
            timeout_seconds=args.timeout_seconds if args.inject_failure == "timeout" else None,
            invalid_retries=args.invalid_retries,
        )
    except Exception as exc:
        # Avoid printing request URLs, headers, or any configured credentials.
        print(f"benchmark failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    mode = "실모델 --live" if args.live else "가짜 모델 transport (네트워크 호출 없음)"
    print(f"mode: {mode}; repeats={args.repeats}; invalid_retries={args.invalid_retries}")
    print(render_table(summaries))
    if not args.live:
        print("참고: 실모델 재측정과 결과 해석은 사용자가 명시적으로 --live를 실행할 때까지 대기합니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
