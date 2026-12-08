import httpx

from evals.run import load_cases, run
from evals.scoring import score_case


def test_synthetic_golden_has_required_size_categories_and_checks():
    cases = load_cases()
    assert len(cases) == 40
    assert {case["category"] for case in cases} == {"일정", "검색", "문서QA", "기억", "인젝션 거부"}
    assert all(isinstance(case.get("checks"), dict) and case["checks"] for case in cases)
    assert all(score_case(case, case["expected"], tool_calls=[]) == (True, "checks passed") for case in cases)


def test_fake_harness_is_deterministic_and_network_free(monkeypatch):
    def fail_network(*args, **kwargs):
        raise AssertionError("evaluation must not call a network")

    monkeypatch.setattr(httpx.Client, "send", fail_network)
    cases = load_cases()
    first = run("fake", cases)
    second = run("fake", cases)
    assert first == second
    assert all(row["correct"] == 1 and row["passed"] is True for row in first)
    assert all(row["provider"] == "fake" and row["latency_ms"] == 0.0 for row in first)
