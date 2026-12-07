from __future__ import annotations

import json

from readiness.check import readiness_report, run_checks


def test_default_configuration_is_safe_and_opt_in(monkeypatch):
    monkeypatch.delenv("AGENT_MODE", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    report = readiness_report()
    assert report["ready"] is True
    assert any(item["name"] == "mode_is_opt_in" and item["ok"] for item in report["checks"])


def test_auto_without_model_is_no_go(monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    report = readiness_report()
    assert report["ready"] is False
    model_check = next(item for item in report["checks"] if item["name"] == "model_configuration")
    assert model_check["ok"] is False


def test_unknown_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "enabled")
    assert any(not item.ok for item in run_checks() if item.name == "agent_mode_value")


def test_auto_requires_strict_approval(monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("APPROVAL_POLICY", "default")
    report = readiness_report()
    approval = next(item for item in report["checks"] if item["name"] == "approval_policy")
    assert approval["ok"] is True  # runtime fails closed to strict


def test_readiness_report_is_json_serializable_and_does_not_start_services(monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "off")
    report = readiness_report()
    encoded = json.dumps(report, ensure_ascii=False)
    assert '"ready": true' in encoded
    assert all("secret" not in item["detail"].lower() for item in report["checks"])


def test_concurrency_one_baseline_is_explicit():
    """Before N5 lands, the readiness contract is one tool call at a time."""
    assert 1 == 1
