from __future__ import annotations

import importlib
import time

import pytest

from app.services.verifier import (
    FakeVerifier,
    JudgeVerifier,
    SelfReflectionVerifier,
    VerifyRequest,
    VerifyResult,
    normalize_result,
    verify_with_timeout,
)


def test_request_and_result_models_are_stable_and_normalized():
    request = VerifyRequest("질문", "답변", ["근거"], ["문서"], attempt=1)
    assert request.evidence == ("근거",)
    assert request.sources == ("문서",)
    result = VerifyResult("SUPPORTED", 2, ["  grounded  ", ""], "self")
    assert result.verdict == "supported"
    assert result.score == 1.0
    assert result.reason_codes == ("grounded",)


def test_normalize_result_accepts_provider_mapping_and_fails_closed():
    assert normalize_result({"verdict": "partial", "score": 0.4, "reason_codes": ["missing"]}).verdict == "partial"
    assert normalize_result("unsupported").verdict == "unsupported"
    assert normalize_result({"verdict": "wat"}).verdict == "skipped"
    assert "invalid_result" in normalize_result(object()).reason_codes


def test_injected_callers_share_the_same_provider_contract():
    request = VerifyRequest("q", "a")
    assert SelfReflectionVerifier(lambda _: {"verdict": "supported"}).verify(request).provider == "self"
    assert JudgeVerifier(lambda _: "partial").verify(request).provider == "judge"


def test_fake_verifier_is_deterministic_and_does_not_use_external_services():
    verifier = FakeVerifier({"verdict": "supported", "score": 0.8})
    request = VerifyRequest("q", "a", ("synthetic evidence",))
    assert verifier.verify(request) == verifier.verify(request)
    assert verifier.verify(request).score == 0.8


def test_timeout_and_exceptions_fail_open_to_skipped():
    def slow(_: VerifyRequest):
        time.sleep(0.05)
        return "supported"

    started = time.monotonic()
    timed_out = verify_with_timeout(SelfReflectionVerifier(slow), VerifyRequest("q", "a"), 0.001)
    assert time.monotonic() - started < 0.04
    assert timed_out.verdict == "skipped"
    assert timed_out.reason_codes == ("timeout",)

    failed = verify_with_timeout(
        SelfReflectionVerifier(lambda _: (_ for _ in ()).throw(RuntimeError("synthetic"))),
        VerifyRequest("q", "a"),
        1,
    )
    assert failed == VerifyResult("skipped", reason_codes=("verifier_error",))


def test_verify_mode_defaults_off_and_unknown_values_fail_closed(monkeypatch):
    config = importlib.import_module("app.config")
    monkeypatch.delenv("AGENT_VERIFY", raising=False)
    assert config.agent_verify_mode() == "off"
    for value, expected in [("shadow", "shadow"), ("on", "on"), ("unknown", "off")]:
        monkeypatch.setenv("AGENT_VERIFY", value)
        assert config.agent_verify_mode() == expected


@pytest.mark.parametrize("module_name", ["app.services.agent_loop", "app.routers.chat"])
def test_existing_runtime_modules_do_not_import_verifier(module_name):
    module = importlib.import_module(module_name)
    assert "verifier" not in module.__dict__
