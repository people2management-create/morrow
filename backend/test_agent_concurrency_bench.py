from __future__ import annotations

from scripts import agent_concurrency_bench as bench


def test_fake_benchmark_proves_read_tool_concurrency_and_stable_result_order():
    summaries = bench.run_benchmark(repeats=1, delays=(0.2,) * 6)
    by_concurrency = {row.concurrency: row for row in summaries}

    assert set(by_concurrency) == {1, 3, 6}
    serial = by_concurrency[1]
    triple = by_concurrency[3]
    sextuple = by_concurrency[6]
    assert serial.wall_median >= 1.1
    assert triple.wall_median <= serial.wall_median * 0.6
    assert sextuple.wall_median <= 0.5

    expected_order = tuple(f"n5-read-{ordinal}" for ordinal in range(1, 7))
    for row in summaries:
        assert row.calls_median == 6
        assert row.errors_median == 0
        assert row.order_stable is True
        assert row.result_order == expected_order


def test_read_error_is_isolated_and_remaining_tools_complete():
    result = bench.run_once(
        concurrency=3,
        delays=(0.2,) * 6,
        failure="error",
    )

    statuses = dict(result.statuses)
    assert len(statuses) == 6
    assert statuses["n5-read-3"] == "error"
    assert sum(status == "ok" for status in statuses.values()) == 5
    assert result.result_order == tuple(f"n5-read-{ordinal}" for ordinal in range(1, 7))


def test_read_timeout_is_isolated_and_remaining_tools_complete():
    result = bench.run_once(
        concurrency=3,
        delays=(0.2,) * 6,
        failure="timeout",
        timeout_seconds=0.05,
    )

    statuses = dict(result.statuses)
    assert len(statuses) == 6
    assert statuses["n5-read-3"] == "timeout"
    assert sum(status == "ok" for status in statuses.values()) == 5
    assert result.result_order == tuple(f"n5-read-{ordinal}" for ordinal in range(1, 7))


def test_default_mode_uses_fake_transport_and_renders_required_metrics():
    summaries = bench.run_benchmark(repeats=1, delays=(0.2,) * 6)
    table = bench.render_table(summaries)

    assert "벽시계 중앙값" in table
    assert "모델 요청 중앙값" in table
    assert "도구 시간 합 중앙값" in table
    assert "오류 수/회" in table
    assert "결과 순서" in table
    assert "1 → 2 → 3 → 4 → 5 → 6" in table
