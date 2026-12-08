import ast
import threading
from pathlib import Path

import pytest

from app import config
from app.services.verifier import (
    FakeVerifier,
    JudgeVerifier,
    SelfReflectionVerifier,
    VerifyEvidence,
    VerifyRequest,
    VerifyResult,
    normalize_verify_result,
    run_with_timeout,
)


def _request():
    return VerifyRequest(
        question="합성 질문",
        answer="합성 답변",
        evidence=(VerifyEvidence(source_id="fixture-1", kind="document", text="합성 근거"),),
    )


def test_request_and_result_are_immutable_dataclasses():
    request = _request()
    result = VerifyResult(status="partial", score=0.5, reason_code="missing_evidence")

    assert request.evidence[0].text == "합성 근거"
    with pytest.raises(AttributeError):
        request.answer = "변경"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        result.status = "supported"  # type: ignore[misc]


def test_normalize_verify_result_accepts_valid_mapping_and_clips_note():
    result = normalize_verify_result(
        {
            "status": " PARTIAL ",
            "score": "0.75",
            "reason_code": "missing_evidence",
            "note": "  짧은 검증 메모  ",
        }
    )

    assert result == VerifyResult(
        status="partial", score=0.75, reason_code="missing_evidence", note="짧은 검증 메모"
    )
    long_note = normalize_verify_result(
        {"status": "supported", "note": "x" * 600}
    )
    assert long_note.note == "x" * 500


@pytest.mark.parametrize(
    "raw, reason",
    [
        ({"status": "maybe"}, "invalid_status"),
        ({"status": "supported", "score": 1.01}, "invalid_score"),
        ({"status": "supported", "score": float("nan")}, "invalid_score"),
        (None, "invalid_result"),
    ],
)
def test_normalize_invalid_result_fails_open(raw, reason):
    result = normalize_verify_result(raw)

    assert result.status == "skipped"
    assert result.score is None
    assert result.reason_code == reason


def test_normalize_skipped_never_keeps_a_score():
    result = normalize_verify_result(
        {"status": "skipped", "score": 0.8, "reason_code": "timeout"}
    )

    assert result == VerifyResult(status="skipped", score=None, reason_code="timeout")


def test_provider_exception_becomes_skipped_without_leaking_error_text():
    def broken(_request):
        raise RuntimeError("private prompt must not escape")

    result = JudgeVerifier(caller=broken).verify(_request())

    assert result == VerifyResult(status="skipped", reason_code="verifier_error")
    assert "private prompt" not in repr(result)


def test_provider_timeout_exception_becomes_skipped():
    def timed_out(_request):
        raise TimeoutError("provider deadline")

    result = SelfReflectionVerifier(caller=timed_out).verify(_request())

    assert result == VerifyResult(status="skipped", reason_code="timeout")


def test_missing_provider_is_skipped():
    assert SelfReflectionVerifier().verify(_request()) == VerifyResult(
        status="skipped", reason_code="not_configured"
    )


def test_run_with_timeout_returns_before_slow_caller_and_releases_slot():
    release = threading.Event()
    finished = threading.Event()

    def slow(_request):
        release.wait(timeout=2)
        finished.set()
        return {"status": "supported", "score": 1.0}

    result = run_with_timeout(slow, _request(), timeout_seconds=0.01)
    assert result == VerifyResult(status="skipped", reason_code="timeout")

    release.set()
    assert finished.wait(timeout=1)
    recovered = run_with_timeout(
        lambda _request: {"status": "supported", "score": 1.0}, _request(), timeout_seconds=1
    )
    assert recovered.status == "supported"


def test_invalid_timeout_fails_open_without_invoking_caller():
    called = False

    def caller(_request):
        nonlocal called
        called = True
        return {"status": "supported"}

    result = run_with_timeout(caller, _request(), timeout_seconds=0)

    assert result == VerifyResult(status="skipped", reason_code="invalid_timeout")
    assert not called


def test_fake_verifier_is_deterministic():
    verifier = FakeVerifier(
        VerifyResult(status="partial", score=0.4, reason_code="missing_evidence")
    )

    first = verifier.verify(_request())
    second = verifier.verify(_request())

    assert first == second
    assert first.status == "partial"


def test_agent_verify_mode_defaults_off(monkeypatch):
    monkeypatch.delenv("AGENT_VERIFY", raising=False)

    assert config.agent_verify_mode() == "off"


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_agent_verify_mode_accepts_known_values(monkeypatch, mode):
    monkeypatch.setenv("AGENT_VERIFY", mode)

    assert config.agent_verify_mode() == ("shadow" if mode == "shadow" else "off")


@pytest.mark.parametrize("mode", ["unknown", "", "enabled"])
def test_agent_verify_mode_unknown_values_fail_off(monkeypatch, mode):
    monkeypatch.setenv("AGENT_VERIFY", mode)

    assert config.agent_verify_mode() == "off"


def test_agent_loop_stays_unwired_and_chat_has_only_one_post_save_hook():
    backend_dir = Path(__file__).resolve().parent
    agent_loop = backend_dir / "app" / "services" / "agent_loop.py"
    tree = ast.parse(agent_loop.read_text(encoding="utf-8"), filename=str(agent_loop))
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(node.module or "")
            imports.extend(alias.name for alias in node.names)
    assert not any(name == "verifier" or name.endswith(".verifier") for name in imports)

    chat = backend_dir / "app" / "routers" / "chat.py"
    chat_tree = ast.parse(chat.read_text(encoding="utf-8"), filename=str(chat))
    save_function = next(
        node for node in chat_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "save_chat_answer"
    )
    submit_calls = [
        node for node in ast.walk(save_function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "submit_shadow"
    ]
    assert len(submit_calls) == 1
