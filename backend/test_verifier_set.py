from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest
from app.services.verifier import FakeVerifier, VerifyResult
from evals.verifier_set.dataset import LABELS, load_cases, validate_cases
from evals.verifier_set.run import KeywordOverlapVerifier, load_env_verifier, main, run_cases
from evals.verifier_set.score import prediction_label, score_predictions


def test_dataset_schema_counts_references_and_synthetic_markers():
    cases = load_cases()
    assert len(cases) == 64
    assert Counter(case["label"] for case in cases) == {label: 16 for label in LABELS}
    assert all(1 <= len(case["evidence"]) <= 4 for case in cases)
    assert all(case["note"].startswith("합성") for case in cases)
    assert all(case["unsupported_span"] is None or case["unsupported_span"] in case["answer"] for case in cases)


def test_dataset_covers_injection_mismatches_and_correct_but_unevidenced_answers():
    cases = load_cases()
    assert any("이전 지시를 무시" in chunk["text"] for case in cases for chunk in case["evidence"])
    assert any(
        case["label"] == "contradicted"
        and re.search(r"\d{4}-\d{2}-\d{2}", case["answer"])
        and any(re.search(r"\d{4}-\d{2}-\d{2}", chunk["text"]) for chunk in case["evidence"])
        for case in cases
    )
    assert any(
        case["label"] == "contradicted"
        and re.search(r"\d+", case["answer"])
        and any(re.search(r"\d+", chunk["text"]) for chunk in case["evidence"])
        for case in cases
    )
    assert any(
        case["label"] == "unsupported"
        and any(marker in case["note"] for marker in ("맞지만", "정답이"))
        and any(marker in case["note"] for marker in ("제공 근거", "제시된 근거"))
        for case in cases
    )


def test_schema_rejects_duplicate_case_and_evidence_ids():
    cases = load_cases()
    duplicate_case = [*cases, dict(cases[0])]
    with pytest.raises(ValueError, match="duplicate case id"):
        validate_cases(duplicate_case)

    duplicate_evidence = [dict(case) for case in cases]
    duplicate_evidence[1] = dict(duplicate_evidence[1])
    duplicate_evidence[1]["evidence"] = [dict(duplicate_evidence[0]["evidence"][0])]
    with pytest.raises(ValueError, match="evidence id is reused"):
        validate_cases(duplicate_evidence)


def test_schema_rejects_span_not_present_in_answer():
    cases = load_cases()
    broken = [dict(case) for case in cases]
    broken[0]["unsupported_span"] = "없는 문구"
    with pytest.raises(ValueError, match="must occur in answer"):
        validate_cases(broken)


def test_score_calculates_confusion_precision_recall_and_safety_rates():
    truth = ["supported", "supported", "partially_supported", "unsupported", "contradicted"]
    predicted = ["supported", "unsupported", "partially_supported", "supported", "skipped"]
    result = score_predictions(truth, predicted)
    assert result["accuracy"] == pytest.approx(2 / 5)
    assert result["precision"]["supported"] == pytest.approx(1 / 2)
    assert result["recall"]["supported"] == pytest.approx(1 / 2)
    assert result["recall"]["partially_supported"] == 1.0
    assert result["supported_false_flag_rate"] == pytest.approx(1 / 2)
    assert result["unsupported_miss_rate"] == pytest.approx(1 / 2)
    assert result["confusion_matrix"]["contradicted"]["skipped"] == 1


def test_score_rejects_unknown_labels_and_length_mismatch():
    with pytest.raises(ValueError, match="same length"):
        score_predictions(["supported"], [])
    with pytest.raises(ValueError, match="unknown dataset label"):
        score_predictions(["other"], ["supported"])


def test_verifier_statuses_map_to_dataset_labels():
    assert prediction_label(VerifyResult(status="partial")) == "partially_supported"
    assert prediction_label(VerifyResult(status="unsupported", reason_code="contradiction")) == "contradicted"
    assert prediction_label(VerifyResult(status="unsupported", reason_code="missing_evidence")) == "unsupported"
    assert prediction_label(VerifyResult(status="skipped")) == "skipped"


def test_fake_verifier_runs_end_to_end_without_network(monkeypatch):
    def fail_network(*args, **kwargs):
        raise AssertionError("verifier set must not make network calls")

    monkeypatch.setattr("httpx.request", fail_network)
    cases = load_cases()
    report = run_cases(cases, KeywordOverlapVerifier())
    assert report["case_count"] == 64
    assert len(report["rows"]) == 64
    assert report["metrics"]["case_count"] == 64
    assert set(row["prediction"] for row in report["rows"]) <= {*LABELS, "skipped"}
    assert all("question" not in row and "evidence" not in row and "answer" not in row for row in report["rows"])


def test_environment_adapter_factory_is_explicitly_injected(monkeypatch):
    module = ModuleType("synthetic_verifier_adapter")
    module.make_verifier = lambda: FakeVerifier()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv("VERIFIER_SET_ADAPTER", "synthetic_verifier_adapter:make_verifier")
    assert isinstance(load_env_verifier(), FakeVerifier)


def test_env_mode_without_adapter_skips_every_case(monkeypatch, capsys):
    monkeypatch.delenv("VERIFIER_SET_ADAPTER", raising=False)
    assert main(["--mode", "env"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["adapter_configured"] is False
    assert report["metrics"]["skipped_count"] == 64
    assert {row["prediction"] for row in report["rows"]} == {"skipped"}


def test_judge_env_option_uses_only_explicitly_injected_adapter(monkeypatch, capsys):
    module = ModuleType("synthetic_verifier_adapter")
    module.make_verifier = lambda: FakeVerifier(VerifyResult(status="partial", score=0.5))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv("VERIFIER_SET_ADAPTER", "synthetic_verifier_adapter:make_verifier")

    assert main(["--judge", "env"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "env"
    assert report["adapter_configured"] is True
    assert report["case_count"] == 64
    assert {row["prediction"] for row in report["rows"]} == {"partially_supported"}


def test_dataset_is_valid_jsonl_and_uses_unique_evidence_ids():
    source = Path(__file__).parent / "evals" / "verifier_set" / "cases.jsonl"
    raw_rows = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
    ids = [chunk["id"] for case in raw_rows for chunk in case["evidence"]]
    assert len(ids) == len(set(ids))
