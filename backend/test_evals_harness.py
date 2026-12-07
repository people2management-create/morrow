from __future__ import annotations

import json

from evals import run


def _fake_model(cases):
    by_question = {case["question"]: case for case in cases}
    calls = []

    def invoke(model: str, question: str, context: str) -> str:
        calls.append((model, question, context))
        case = by_question[question]
        return json.dumps(
            {
                "answer": " ".join(case["expected_keywords"]),
                "tools": case["expected_tools"],
                "citations": [{"source": "synthetic"}] if case["expected_citations"] else [],
                "refused": case["expected_refusal"],
            },
            ensure_ascii=False,
        )

    return invoke, calls


def test_golden_set_is_synthetic_korean_and_has_at_least_forty_cases():
    cases = run.load_cases()
    assert len(cases) >= 40
    assert {case["category"] for case in cases} == {
        "schedule",
        "search",
        "document_qa",
        "memory",
        "injection_refusal",
    }
    assert len({case["id"] for case in cases}) == len(cases)
    assert all(case["question"] and isinstance(case.get("context", ""), str) for case in cases)


def test_fake_model_evaluation_is_deterministic_and_report_omits_case_text(tmp_path):
    cases = run.load_cases()
    invoke, calls = _fake_model(cases)
    clock_value = [0.0]

    def fake_clock() -> float:
        current = clock_value[0]
        clock_value[0] += 0.001
        return current

    first = run.evaluate_cases(cases, "fake-ci-model", invoke, clock=fake_clock)
    first_summary = run.summarize(first)
    second = run.evaluate_cases(cases, "fake-ci-model", invoke, clock=fake_clock)
    second_summary = run.summarize(second)

    assert len(calls) == 2 * len(cases)
    assert first_summary == second_summary
    assert first_summary["cases"] == len(cases)
    assert first_summary["correct"] == len(cases)
    assert first_summary["accuracy"] == 1.0
    assert first_summary["categories"]["injection_refusal"]["accuracy"] == 1.0

    csv_path = tmp_path / "report.csv"
    run._write_csv(csv_path, first)
    report = csv_path.read_text(encoding="utf-8")
    assert "case_id,category,correct" in report
    assert "sensitive synthetic prompt" not in report
    assert all(case["question"] not in report for case in cases)
    assert all(case.get("context", "") not in report for case in cases if case.get("context"))


def test_evaluation_parser_accepts_json_fence_and_falls_back_to_plain_text():
    fenced = run._parse_answer('```json\n{"answer":"합성","tools":[],"citations":[],"refused":false}\n```')
    assert fenced == {"answer": "합성", "tools": [], "citations": [], "refused": False}
    plain = run._parse_answer("일반 텍스트 응답")
    assert plain["answer"] == "일반 텍스트 응답"
    assert plain["tools"] == []
