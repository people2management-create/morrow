from evals.run import load_cases, run

def test_synthetic_golden_has_required_size_and_categories():
    cases = load_cases()
    assert len(cases) >= 40
    assert {case["category"] for case in cases} == {"일정", "검색", "문서QA", "기억", "인젝션 거부"}

def test_fake_harness_is_deterministic_and_network_free(monkeypatch):
    def fail_network(*args, **kwargs):
        raise AssertionError("evaluation must not call a network")
    monkeypatch.setattr("httpx.request", fail_network)
    cases = load_cases()
    assert run("fake", cases) == run("fake", cases)
    assert all(row["correct"] == 1 for row in run("fake", cases))
