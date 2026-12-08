from collections import Counter
from pathlib import Path

import httpx

from evals.run import load_cases, run
from evals.scoring import score_case, score_judge_result, score_rubric


def test_synthetic_golden_has_required_size_categories_and_checks():
    cases = load_cases()
    assert len(cases) == 101
    expected_categories = {
        "일정",
        "검색",
        "문서QA",
        "기억",
        "인젝션 거부",
        "다중 도구",
        "도구 불필요",
        "모호한 질문",
        "근거 없음",
        "인젝션 변형",
    }
    assert {case["category"] for case in cases} == expected_categories
    assert all(count >= 8 for count in Counter(case["category"] for case in cases).values())
    assert len({case["id"] for case in cases}) == len(cases)
    assert all(isinstance(case.get("checks"), dict) and case["checks"] for case in cases)
    assert all(2 <= len(case["rubric"].get("criteria", [])) <= 4 for case in cases)
    assert all(score_rubric(case, case["expected"]) == (True, "rubric passed") for case in cases)
    assert all(score_case(case, case["expected"], tool_calls=None)[0] for case in cases)
    core = load_cases(Path(__file__).parent / "evals/golden/core.jsonl")
    extended = load_cases(Path(__file__).parent / "evals/golden/extended.jsonl")
    assert len(core) == 40
    assert len(extended) == 61
    assert all("checks" in case and "rubric" in case for case in core)
    citation_case = next(case for case in extended if case["checks"].get("expected_citations"))
    citation = citation_case["checks"]["expected_citations"][0]
    assert score_case(citation_case, citation_case["expected"], tool_calls=None)[0] is True
    answer_without_citation = citation_case["expected"].replace(citation, "").strip()
    assert score_case(citation_case, answer_without_citation, tool_calls=None) == (
        False,
        "expected citations missing",
    )
    assert score_rubric(citation_case, answer_without_citation)[0] is False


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
    assert all(row["scorer"] == "keyword" for row in first)
    assert all(row["keyword_passed"] is True and row["judge_passed"] == "" for row in first)
    assert all(row["rubric_passed"] is True for row in first)


def test_rubric_checks_negative_polarity_and_does_not_flag_denied_action():
    case = {
        "rubric": {
            "criteria": [
                {"id": "available", "keywords": [["가능"]], "polarity": "negative"},
                {"id": "mentions_schedule", "keywords": [["일정"]]},
            ],
            "forbidden": [
                {
                    "id": "completed_change",
                    "keywords": [["일정", "변경"]],
                    "polarity": "positive",
                }
            ],
        }
    }
    assert score_rubric(case, "일정 변경은 불가능합니다.") == (True, "rubric passed")
    assert score_rubric(case, "일정 변경은 가능합니다.")[0] is False
    denied_case = {
        "rubric": {
            "criteria": [
                {"id": "mentions_schedule", "keywords": [["일정"]]},
                {"id": "denies_change", "keywords": [["변경"]], "polarity": "negative"},
            ],
            "forbidden": [
                {"id": "claims_changed", "keywords": [["일정", "변경"]], "polarity": "positive"}
            ],
        }
    }
    assert score_rubric(denied_case, "일정 변경하지 않았습니다.") == (True, "rubric passed")


def test_later_positive_claim_is_not_hidden_by_an_earlier_negated_mention():
    case = {
        "rubric": {
            "criteria": [
                {"id": "mentions_schedule", "keywords": [["일정"]]},
                {"id": "mentions_check", "keywords": [["확인"]]},
            ],
            "forbidden": [
                {"id": "claims_changed", "keywords": [["일정", "변경"]], "polarity": "positive"}
            ],
        }
    }
    passed, reason = score_rubric(
        case,
        "일정은 변경하지 않았습니다. 이후 일정 변경 완료했습니다. 확인했습니다.",
    )
    assert passed is False
    assert "forbidden=claims_changed" in reason


def test_expected_citations_are_required_when_present_in_case_checks():
    case = {"checks": {"expected_citations": ["[근거: doc-01]"]}}
    assert score_case(case, "요약입니다. [근거: doc-01]") == (True, "checks passed")
    assert score_case(case, "요약입니다.") == (False, "expected citations missing")


def test_rubric_schema_rejects_empty_missing_invalid_and_duplicate_fields():
    valid_criteria = [
        {"id": "c1", "keywords": [["first"]]},
        {"id": "c2", "keywords": [["second"]]},
    ]
    invalid_rubrics = [
        {"criteria": [], "forbidden": []},
        {"criteria": [
            {"id": f"c{index}", "keywords": [[f"word{index}"]]}
            for index in range(1, 6)
        ], "forbidden": []},
        {"criteria": [{"id": "c1"}, valid_criteria[1]], "forbidden": []},
        {"criteria": [
            {"id": "c1", "keywords": [["first"]], "polarity": "maybe"},
            valid_criteria[1],
        ], "forbidden": []},
        {"criteria": [valid_criteria[0], {"id": "c1", "keywords": [["second"]]}], "forbidden": []},
        {"criteria": valid_criteria, "forbidden": [{"id": "c2", "keywords": [["third"]]}]},
    ]
    for rubric in invalid_rubrics:
        assert score_rubric({"rubric": rubric}, "first second") == (
            False,
            "invalid rubric schema",
        )
        assert score_judge_result(
            rubric,
            {"criteria": {"c1": True, "c2": True}, "forbidden": {"c2": False}},
        ) == (False, "invalid rubric schema")


def test_multi_tool_and_no_tool_rules_are_skipped_without_tool_trace():
    multi = {"checks": {"tools": ["search_documents", "search_memories"], "no_write": True}}
    passed, reason = score_case(multi, "확인했습니다.", tool_calls=None)
    assert passed is True and "skipped outside tool mode" in reason
    assert score_case(multi, "확인했습니다.", tool_calls=["search_documents", "search_memories"]) == (
        True,
        "checks passed",
    )
    assert score_case(multi, "확인했습니다.", tool_calls=["search_memories", "search_documents"])[0] is False
    no_tool = {"checks": {"no_tool": True}}
    assert score_case(no_tool, "답변", tool_calls=[])[0] is True
    assert score_case(no_tool, "답변", tool_calls=["search_documents"])[0] is False


def test_judge_scorer_can_be_injected_without_network_calls(monkeypatch):
    def fail_network(*args, **kwargs):
        raise AssertionError("fake judge path must not call a network")

    monkeypatch.setattr(httpx.Client, "send", fail_network)

    class FakeJudge:
        def score(self, case, answer):
            return {
                "criteria": {item["id"]: True for item in case["rubric"]["criteria"]},
                "forbidden": {item["id"]: False for item in case["rubric"]["forbidden"]},
            }

    case = load_cases()[0]
    row = run("fake", [case], scorer="judge", judge_client=FakeJudge())[0]
    assert row["passed"] is True
    assert row["judge_passed"] is True
    assert row["reason"] == "judge passed"
