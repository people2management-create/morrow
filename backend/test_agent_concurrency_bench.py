from __future__ import annotations

import json

from scripts import agent_concurrency_bench as bench


def _event(name: str, marker: str, call_id: str, *, args_json: str | None = None) -> dict:
    return {
        "event": "tool_result",
        "data": {"id": call_id, "name": name, "status": "ok"},
        "record": {
            "call_id": call_id,
            "tool": name,
            "args_json": args_json or json.dumps({"marker": marker}),
            "status": "ok",
            "duration_ms": 100,
        },
    }


def test_order_comparison_uses_tool_name_and_normalized_arguments_not_call_id():
    first = [
        _event("lookup", "x", "call-one", args_json='{"marker":"x","options":{"b":2,"a":1}}'),
        _event("update", "y", "call-two"),
    ]
    same_calls_new_ids_and_key_order = [
        _event("lookup", "x", "different-id", args_json='{"options":{"a":1,"b":2},"marker":"x"}'),
        _event("update", "y", "another-id"),
    ]
    reordered = list(reversed(same_calls_new_ids_and_key_order))

    first_order = bench._result_order(first)
    assert first_order == bench._result_order(same_calls_new_ids_and_key_order)
    assert first_order != bench._result_order(reordered)


def test_fixed_delay_workload_has_same_expected_sum_at_all_concurrency_levels():
    delays = {name: delay for name, _marker, delay in bench.FIXED_TOOLS}
    assert delays == {
        "slow_a": 0.3,
        "slow_b": 0.5,
        "slow_c": 0.7,
        "slow_d": 0.5,
        "slow_e": 0.3,
        "slow_f": 0.7,
    }
    assert sum(delays.values()) == 3.0
    assert bench._expected_invocations() == tuple(
        (name, bench._normalize_arguments({"marker": marker}))
        for name, marker, _delay in bench.FIXED_TOOLS
    )
    assert set(bench.CONCURRENCY_LEVELS) == {1, 3, 6}


def test_fake_benchmark_proves_read_tool_concurrency_equal_load_and_stable_order():
    summaries = bench.run_benchmark(repeats=1)
    by_concurrency = {row.concurrency: row for row in summaries}
    assert set(by_concurrency) == {1, 3, 6}
    serial = by_concurrency[1]
    triple = by_concurrency[3]
    sextuple = by_concurrency[6]
    assert serial.wall_median is not None and serial.wall_median >= 2.8
    assert triple.wall_median is not None and triple.wall_median <= serial.wall_median * 0.6
    assert sextuple.wall_median is not None and sextuple.wall_median <= 0.9
    expected_order = bench._expected_invocations()
    tool_sums = []
    for row in summaries:
        assert row.valid_runs == row.required_runs == 1
        assert row.attempts == 1
        assert row.invalid_attempts == 0
        assert row.calls_median == 6
        assert row.errors_median == 0
        assert row.order_stable is True
        assert row.result_order == expected_order
        assert row.tool_sum_median is not None
        assert abs(row.tool_sum_median - 3.0) < 0.2
        tool_sums.append(row.tool_sum_median)
    assert max(tool_sums) - min(tool_sums) < 0.2

    table = bench.render_table(summaries)
    assert "중앙값/최소/최대" in table
    assert "모델 변동" in table
    assert "slow_a=0.3s" in table
    assert "slow_f=0.7s" in table
    assert "slow_a → slow_b → slow_c → slow_d → slow_e → slow_f" in table


def test_error_is_isolated_and_remaining_fixed_tools_complete():
    result = bench.run_once(concurrency=3, failure="error")
    statuses = {invocation[0]: status for invocation, status in result.statuses}
    assert len(statuses) == 6
    assert statuses["slow_c"] == "error"
    assert sum(status == "ok" for status in statuses.values()) == 5
    assert result.result_order == bench._expected_invocations()


def test_timeout_is_isolated_and_remaining_fixed_tools_complete():
    result = bench.run_once(
        concurrency=3,
        failure="timeout",
        timeout_seconds=0.05,
    )
    statuses = {invocation[0]: status for invocation, status in result.statuses}
    assert len(statuses) == 6
    assert statuses["slow_c"] == "timeout"
    assert sum(status == "ok" for status in statuses.values()) == 5
    assert result.result_order == bench._expected_invocations()


def test_default_fake_mode_never_constructs_an_external_http_transport(monkeypatch):
    def forbidden_transport(*_args, **_kwargs):
        raise AssertionError("default N5 tests must not create a network transport")

    monkeypatch.setattr(bench.httpx, "HTTPTransport", forbidden_transport)
    result = bench.run_once(concurrency=6)
    assert result.invalid_reason is None
    assert len(result.result_order) == bench.EXPECTED_CALL_COUNT


def test_wrong_call_count_is_invalid_and_retried_before_reporting(monkeypatch):
    expected = bench._expected_invocations()
    invalid = bench.RunMetrics(
        wall_seconds=4.0,
        model_seconds=0.1,
        tool_seconds=2.5,
        result_order=expected[:-1],
        statuses=tuple((invocation, "ok") for invocation in expected[:-1]),
        invalid_reason="tool_count=5/6",
    )
    valid = bench.RunMetrics(
        wall_seconds=1.0,
        model_seconds=0.1,
        tool_seconds=3.0,
        result_order=expected,
        statuses=tuple((invocation, "ok") for invocation in expected),
    )
    calls = {level: 0 for level in bench.CONCURRENCY_LEVELS}

    def fake_run_once(*, concurrency: int, **_kwargs):
        calls[concurrency] += 1
        if concurrency == 1 and calls[concurrency] == 1:
            return invalid
        return valid

    monkeypatch.setattr(bench, "run_once", fake_run_once)
    summaries = bench.run_benchmark(repeats=1, invalid_retries=1)
    serial = summaries[0]
    assert serial.concurrency == 1
    assert serial.valid_runs == 1
    assert serial.attempts == 2
    assert serial.invalid_attempts == 1
    assert serial.invalid_reasons == ("tool_count=5/6",)
    assert "tool_count=5/6×1" in bench.render_table(summaries)


def test_wrong_tool_set_is_invalid_even_when_call_count_matches():
    expected = bench._expected_invocations()
    duplicate_name_wrong_marker = (expected[0], expected[1], expected[2], expected[3], expected[4], expected[0])
    assert bench._workload_error(expected) is None
    assert bench._workload_error(expected[:-1]) == "tool_count=5/6"
    assert bench._workload_error(duplicate_name_wrong_marker) == "tool_set_or_arguments_mismatch"
