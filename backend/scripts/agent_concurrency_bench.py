#!/usr/bin/env python3
"""Measure read-tool concurrency with deterministic delayed tools.

The default mode uses an in-process fake model transport and never makes a
network request. Real-model measurements require an explicit ``--live`` flag
and an operator-provided OpenAI-compatible endpoint in the environment.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ConfigDict, Field

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import agent_loop  # noqa: E402
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult  # noqa: E402

CONCURRENCY_LEVELS = (1, 3, 6)
DEFAULT_DELAYS = (0.2, 0.3, 0.4, 0.5, 0.6, 0.7)
FAILURE_ORDINAL = 3
FailureMode = Literal["error", "timeout"] | None


class DelayedReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ordinal: int = Field(ge=1, le=6)
    delay_s: float = Field(ge=0.2, le=1.0)


@dataclass(frozen=True)
class RunMetrics:
    wall_seconds: float
    model_seconds: float
    tool_seconds: float
    result_order: tuple[str, ...]
    statuses: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Summary:
    concurrency: int
    wall_median: float
    model_median: float
    tool_sum_median: float
    calls_median: float
    errors_median: float
    result_order: tuple[str, ...]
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


def _call_id(ordinal: int) -> str:
    return f"n5-read-{ordinal}"


def _tool_calls(delays: tuple[float, ...]) -> list[dict[str, Any]]:
    return [
        {
            "id": _call_id(ordinal),
            "type": "function",
            "function": {
                "name": f"slow_read_{ordinal}",
                "arguments": json.dumps({"ordinal": ordinal, "delay_s": delay}),
            },
        }
        for ordinal, delay in enumerate(delays, start=1)
    ]


def _registry_for(
    delays: tuple[float, ...],
    *,
    failure: FailureMode,
    timeout_seconds: float | None,
) -> ToolRegistry:
    registry = ToolRegistry()
    for ordinal, requested_delay in enumerate(delays, start=1):
        def run(
            _ctx: ToolContext,
            args: dict[str, Any],
            *,
            tool_ordinal: int = ordinal,
            tool_delay: float = requested_delay,
        ) -> ToolResult:
            delay = float(args["delay_s"])
            if failure == "timeout" and timeout_seconds is not None:
                # Diagnostic timeout tests keep peers short so only the selected
                # tool times out; normal benchmark runs always use the requested delay.
                if tool_ordinal == FAILURE_ORDINAL:
                    delay = timeout_seconds + 0.15
                else:
                    delay = min(delay, timeout_seconds / 4)
            time.sleep(delay)
            if failure == "error" and tool_ordinal == FAILURE_ORDINAL:
                raise RuntimeError("synthetic read failure")
            return ToolResult(
                ok=True,
                content={"ordinal": tool_ordinal, "delay_s": tool_delay},
                summary=f"read {tool_ordinal}",
            )

        registry.register(
            Tool(
                name=f"slow_read_{ordinal}",
                description=(
                    f"Read-only benchmark tool {ordinal}; wait for the delay_s in its input "
                    "and return its ordinal."
                ),
                parameters=DelayedReadArgs.model_json_schema(),
                risk="read",
                run=run,
                input_model=DelayedReadArgs,
            )
        )
    return registry


def _fake_model_transport(delays: tuple[float, ...]) -> httpx.BaseTransport:
    request_count = 0
    calls = _tool_calls(delays)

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


def _validate_delays(delays: tuple[float, ...]) -> None:
    if len(delays) != 6:
        raise ValueError("exactly six delay values are required")
    if any(not math.isfinite(value) or value < 0.2 or value > 1.0 for value in delays):
        raise ValueError("each delay must be between 0.2 and 1.0 seconds")


def run_once(
    *,
    concurrency: int,
    delays: tuple[float, ...] = DEFAULT_DELAYS,
    live: bool = False,
    failure: FailureMode = None,
    timeout_seconds: float | None = None,
) -> RunMetrics:
    """Run one six-tool turn and return aggregate timings and ordering."""
    _validate_delays(delays)
    if concurrency not in CONCURRENCY_LEVELS:
        raise ValueError("concurrency must be one of 1, 3, or 6")
    if failure == "timeout" and (timeout_seconds is None or timeout_seconds <= 0):
        raise ValueError("timeout_seconds must be positive for timeout diagnostics")
    if live and failure is not None:
        raise ValueError("failure injection is available only with the fake model")
    if live and not (os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL")):
        raise ValueError("--live requires OPENAI_API_BASE or OPENAI_BASE_URL to be set")

    model_timings: list[float] = []
    inner_transport = httpx.HTTPTransport() if live else _fake_model_transport(delays)
    measured_transport = TimingTransport(inner_transport, model_timings)
    registry = _registry_for(delays, failure=failure, timeout_seconds=timeout_seconds)
    messages = [
        {
            "role": "user",
            "content": (
                "Concurrency benchmark: call each available slow_read tool exactly once, "
                "using its supplied ordinal and delay_s values. Do not call any other tool. "
                "After all six results, reply with a short completion message."
            ),
        }
    ]
    env = {
        "AGENT_TOOL_CONCURRENCY": str(concurrency),
        "AGENT_MAX_STEPS": "3",
        "AGENT_MAX_TOOL_CALLS": "6",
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
    result_order = tuple(
        str(event.get("data", {}).get("id"))
        for event in events
        if event.get("event") == "tool_result"
    )
    complete = next((event for event in reversed(events) if event.get("event") == "complete"), {})
    records = complete.get("data", {}).get("tool_records", [])
    statuses = tuple(
        (str(record.get("call_id", "")), str(record.get("status", "unknown")))
        for record in records
    )
    tool_seconds = sum(
        max(0, int(record.get("duration_ms", 0) or 0)) for record in records
    ) / 1000
    return RunMetrics(
        wall_seconds=wall_seconds,
        model_seconds=sum(model_timings),
        tool_seconds=tool_seconds,
        result_order=result_order,
        statuses=statuses,
    )


def run_benchmark(
    *,
    repeats: int = 3,
    delays: tuple[float, ...] = DEFAULT_DELAYS,
    live: bool = False,
    failure: FailureMode = None,
    timeout_seconds: float | None = None,
) -> list[Summary]:
    """Run the same six read calls at concurrency 1, 3, and 6."""
    _validate_delays(delays)
    if repeats < 1 or repeats > 20:
        raise ValueError("repeats must be between 1 and 20")
    summaries: list[Summary] = []
    expected_order = tuple(_call_id(ordinal) for ordinal in range(1, 7))
    for concurrency in CONCURRENCY_LEVELS:
        runs = [
            run_once(
                concurrency=concurrency,
                delays=delays,
                live=live,
                failure=failure,
                timeout_seconds=timeout_seconds,
            )
            for _ in range(repeats)
        ]
        baseline_order = runs[0].result_order
        summaries.append(
            Summary(
                concurrency=concurrency,
                wall_median=statistics.median(run.wall_seconds for run in runs),
                model_median=statistics.median(run.model_seconds for run in runs),
                tool_sum_median=statistics.median(run.tool_seconds for run in runs),
                calls_median=statistics.median(len(run.statuses) for run in runs),
                errors_median=statistics.median(
                    sum(status != "ok" for _call_id_value, status in run.statuses)
                    for run in runs
                ),
                result_order=baseline_order,
                order_stable=all(run.result_order == baseline_order for run in runs)
                and (live or baseline_order == expected_order),
            )
        )
    return summaries


def render_table(summaries: list[Summary]) -> str:
    lines = [
        "| 동시성 | 벽시계 중앙값(s) | 모델 요청 중앙값(s) | 도구 시간 합 중앙값(s) | 호출 수/회 | 오류 수/회 | 결과 순서 |",
        "|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in summaries:
        order = " → ".join(call_id.rsplit("-", 1)[-1] for call_id in row.result_order) or "없음"
        if not row.order_stable:
            order = f"불안정 ({order})"
        lines.append(
            f"| {row.concurrency} | {row.wall_median:.3f} | {row.model_median:.3f} | "
            f"{row.tool_sum_median:.3f} | {row.calls_median:g} | {row.errors_median:g} | {order} |"
        )
    return "\n".join(lines)


def _parse_delays(value: str) -> tuple[float, ...]:
    try:
        delays = tuple(float(part.strip()) for part in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("delays must be comma-separated numbers") from exc
    try:
        _validate_delays(delays)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return delays


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        help="use the configured real model endpoint (OPENAI_API_BASE or OPENAI_BASE_URL)",
    )
    parser.add_argument("--repeats", type=int, default=3, help="runs per concurrency level (1-20)")
    parser.add_argument(
        "--delays",
        type=_parse_delays,
        default=DEFAULT_DELAYS,
        help="six comma-separated per-tool delays in seconds (each 0.2-1.0)",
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
            delays=args.delays,
            live=args.live,
            failure=args.inject_failure,
            timeout_seconds=args.timeout_seconds if args.inject_failure == "timeout" else None,
        )
    except Exception as exc:
        # Avoid printing request URLs, headers, or any configured credentials.
        print(f"benchmark failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    mode = "실모델 --live" if args.live else "가짜 모델 transport"
    print(f"mode: {mode}; repeats={args.repeats}; delays_s={','.join(f'{value:g}' for value in args.delays)}")
    print(render_table(summaries))
    if not args.live:
        print("참고: 실모델 비교가 아닙니다. 실제 비교는 사용자가 --live를 명시해 실행해야 합니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
