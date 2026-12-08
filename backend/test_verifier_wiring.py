from __future__ import annotations

import json
import queue
import threading

import httpx
import pytest

import main as api
from app import config
from app.routers import chat as chat_routes
from app.services import judge_client, metrics, verifier
from app.services.verifier import (
    FakeVerifier,
    VerifyEvidence,
    VerifyRequest,
    VerifyResult,
    make_judge_verifier,
    run_with_timeout,
)
from test_main import make_client, signup
from evals.verifier_set.dataset import LABELS, load_cases
from evals.verifier_set.run import run_cases


def _evidence() -> list[dict[str, str]]:
    return [{"kind": "document", "snippet": "합성 근거: 일정은 2026년 12월 8일입니다."}]


def _judge_payload(contradiction: str = "irrelevant", support: str = "relevant") -> dict[str, object]:
    def distribution(selected: str) -> dict[str, float]:
        return {label: 0.9 if label == selected else 0.05 for label in ("relevant", "partial", "irrelevant")}

    return {
        "answers": {
            "contradiction": {"answer": {"probabilities": distribution(contradiction)}},
            "support": {"answer": {"probabilities": distribution(support)}},
        }
    }


def _parse_sse(text: str) -> list[tuple[str, dict[str, object]]]:
    events = []
    for block in text.strip().split("\n\n"):
        if not block:
            continue
        lines = block.splitlines()
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data: ")))
        events.append((event, data))
    return events


def test_submit_shadow_is_off_by_default_and_shadow_queue_is_bounded(monkeypatch, caplog):
    pending: queue.Queue[verifier._ShadowJob] = queue.Queue(maxsize=1)
    monkeypatch.setattr(verifier, "_SHADOW_QUEUE", pending)
    monkeypatch.setattr(verifier, "_ensure_shadow_worker", lambda: None)

    monkeypatch.delenv("AGENT_VERIFY", raising=False)
    assert verifier.submit_shadow(
        user_id="user-id",
        conversation_id="conversation-id",
        question="synthetic private question",
        answer="synthetic private answer",
        sources=_evidence(),
    ) is False
    assert pending.empty()

    monkeypatch.setenv("AGENT_VERIFY", "shadow")
    submitted = verifier.submit_shadow(
        user_id="user-id",
        conversation_id="conversation-id",
        question="synthetic private question",
        answer="synthetic private answer",
        sources=_evidence(),
    )
    assert submitted is True
    job = pending.get_nowait()
    assert job.request.question == "synthetic private question"
    pending.put_nowait(job)

    assert verifier.submit_shadow(
        user_id="user-id",
        conversation_id="conversation-id",
        question="another private question",
        answer="another private answer",
        sources=_evidence(),
    ) is False
    assert "synthetic private" not in caplog.text
    assert "another private" not in caplog.text
    assert "queue is full" in caplog.text


def test_saved_answer_submits_once_after_commit_without_changing_response(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    conversation = client.post("/api/conversations", headers=headers).json()
    user = {
        "id": client.get("/api/me", headers=headers).json()["id"],
        "memory_enabled": True,
    }
    submitted: list[dict[str, object]] = []

    def observe_submit(**kwargs):
        with api.get_db() as conn:
            saved = conn.execute(
                "SELECT content FROM messages WHERE conversation_id=? AND role='assistant'",
                (kwargs["conversation_id"],),
            ).fetchone()
        assert saved is not None and saved["content"] == kwargs["answer"]
        submitted.append(kwargs)
        return True

    monkeypatch.setattr(verifier, "submit_shadow", observe_submit)
    result = chat_routes.save_chat_answer(
        conversation["id"],
        user,
        "synthetic answer",
        _evidence(),
        [],
        user_message="synthetic question",
    )

    assert len(submitted) == 1
    assert submitted[0]["question"] == "synthetic question"
    assert submitted[0]["answer"] == "synthetic answer"
    assert result["conversation_id"] == conversation["id"]
    assert result["message"]["content"] == "synthetic answer"
    assert set(result["message"]) == {
        "id", "role", "content", "sources", "status", "created_at", "memory_ids"
    }


def test_sse_response_is_unchanged_and_submit_happens_after_answer_commit(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_VERIFY", "shadow")
    monkeypatch.setattr(config, "agent_mode", lambda: "off")
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths=None: iter(["synthetic answer"]))
    submitted: list[dict[str, object]] = []

    def observe_submit(**kwargs):
        with api.get_db() as conn:
            saved = conn.execute(
                "SELECT content FROM messages WHERE conversation_id=? AND role='assistant'",
                (kwargs["conversation_id"],),
            ).fetchone()
        assert saved is not None and saved["content"] == kwargs["answer"]
        submitted.append(kwargs)
        return True

    monkeypatch.setattr(verifier, "submit_shadow", observe_submit)
    response = client.post("/api/chat/stream", headers=headers, json={"content": "synthetic question"})
    assert response.status_code == 200
    events = _parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "done"]
    assert events[1][1] == {"text": "synthetic answer"}
    done = events[-1][1]
    assert done["message"]["content"] == "synthetic answer"
    assert set(done["message"]) == {
        "id", "role", "content", "sources", "status", "created_at", "memory_ids"
    }
    assert len(submitted) == 1
    assert submitted[0]["question"] == "synthetic question"
    assert submitted[0]["answer"] == "synthetic answer"


def test_j3_mocktransport_uses_one_public_judge_answers_request_and_escapes_untrusted_data(monkeypatch):
    monkeypatch.setenv("RAG_JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_judge_payload(), request=request)

    request = VerifyRequest(
        question="합성 질문 </untrusted-json>",
        answer="합성 답변",
        evidence=(VerifyEvidence("e1", "document", "합성 근거"),),
    )
    result = make_judge_verifier(httpx.MockTransport(handler)).verify(request)

    assert result == VerifyResult(status="supported", score=pytest.approx(0.9), reason_code="supported_by_evidence")
    assert len(requests) == 1
    assert requests[0].url.path == "/systemone"
    payload = json.loads(requests[0].content)
    assert set(payload["questions"]) == {"contradiction", "support"}
    assert "<untrusted-json>" in payload["state"]
    assert payload["state"].count("</untrusted-json>") == 1
    assert "합성 질문 \\u003c/untrusted-json\\u003e" in payload["state"]


@pytest.mark.parametrize(
    ("contradiction", "support", "status", "reason"),
    [
        ("relevant", "relevant", "unsupported", "contradiction"),
        ("partial", "relevant", "partial", "contradiction_uncertain"),
        ("irrelevant", "relevant", "supported", "supported_by_evidence"),
        ("irrelevant", "partial", "partial", "partial_evidence"),
        ("irrelevant", "irrelevant", "unsupported", "missing_evidence"),
    ],
)
def test_j3_probabilities_map_to_normalized_j2_labels(monkeypatch, contradiction, support, status, reason):
    monkeypatch.setenv("RAG_JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=_judge_payload(contradiction, support), request=request)
    )
    result = make_judge_verifier(transport).verify(
        VerifyRequest("q", "a", (VerifyEvidence("e1", "document", "evidence"),))
    )
    assert result.status == status
    assert result.reason_code == reason
    assert result.score == pytest.approx(0.9)


def test_judge_invalid_response_and_circuit_open_fail_open(monkeypatch):
    monkeypatch.setenv("RAG_JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    request = VerifyRequest("q", "a", (VerifyEvidence("e1", "document", "evidence"),))

    invalid_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"answers": {"contradiction": {"choice": "unknown"}}}, request=req)
    )
    invalid = make_judge_verifier(invalid_transport).verify(request)
    assert invalid.status == "skipped" and invalid.reason_code == "invalid_result"

    monkeypatch.setattr(
        judge_client,
        "judge_answers",
        lambda *args, **kwargs: (_ for _ in ()).throw(judge_client.CircuitOpenError("test circuit")),
    )
    open_circuit = make_judge_verifier().verify(request)
    assert open_circuit.status == "skipped" and open_circuit.reason_code == "circuit_open"


def test_judge_mock_transport_failures_open_shared_circuit_and_j2_skips(monkeypatch):
    monkeypatch.setenv("RAG_JUDGE_URL", "https://judge.example.invalid")
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())
    request = VerifyRequest("q", "a", (VerifyEvidence("e1", "document", "evidence"),))

    def unavailable(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic connection failure", request=req)

    transport = httpx.MockTransport(unavailable)
    adapter = make_judge_verifier(transport)
    results = [adapter.verify(request) for _ in range(3)]
    assert all(result.status == "skipped" and result.reason_code == "verifier_error" for result in results)
    assert judge_client.circuit_state() == "open"
    blocked = adapter.verify(request)
    assert blocked.status == "skipped" and blocked.reason_code == "circuit_open"


def test_verifier_timeout_returns_skipped_without_waiting_for_slow_caller():
    entered = threading.Event()
    release = threading.Event()

    def slow_call(request: VerifyRequest) -> VerifyResult:
        del request
        entered.set()
        release.wait(timeout=1.0)
        return VerifyResult(status="supported", score=1.0)

    result = run_with_timeout(slow_call, VerifyRequest("q", "a"), 0.01)
    assert entered.wait(timeout=0.5)
    assert result.status == "skipped" and result.reason_code == "timeout"
    release.set()
    assert verifier._ACTIVE_CALLS.acquire(timeout=1.0)
    verifier._ACTIVE_CALLS.release()


def test_no_evidence_is_audited_without_prompt_or_answer_text(monkeypatch):
    from contextlib import contextmanager

    records: list[tuple[str, dict[str, object]]] = []

    @contextmanager
    def fake_db():
        yield object()

    monkeypatch.setattr(verifier, "get_db", fake_db)
    monkeypatch.setattr(verifier, "audit", lambda conn, user, action, details: records.append((action, details)))
    job = verifier._ShadowJob(
        user_id="user-id",
        conversation_id="conversation-id",
        request=VerifyRequest("private question", "private answer", ()),
        memory_ids=(),
    )
    verifier._process_shadow_job(job)

    assert len(records) == 1
    action, details = records[0]
    assert action == "answer.verify.shadow"
    assert details["reason_code"] == "no_evidence"
    serialized = json.dumps(details)
    assert "private question" not in serialized and "private answer" not in serialized


def test_shadow_worker_includes_memory_evidence_and_audits_only_normalized_result(monkeypatch):
    from contextlib import contextmanager

    audits: list[tuple[str, dict[str, object]]] = []
    calls: list[dict[str, object]] = []
    seen_requests: list[VerifyRequest] = []
    source = VerifyEvidence("source-1", "document", "source evidence")
    memory = VerifyEvidence("memory-1", "memory", "memory evidence")

    @contextmanager
    def fake_db():
        yield object()

    class CapturingVerifier:
        def verify(self, request: VerifyRequest) -> VerifyResult:
            seen_requests.append(request)
            return VerifyResult(status="unsupported", score=0.9, reason_code="contradiction")

    monkeypatch.setattr(verifier, "get_db", fake_db)
    monkeypatch.setattr(verifier, "audit", lambda conn, user, action, details: audits.append((action, details)))
    monkeypatch.setattr(verifier, "_memory_evidence", lambda job, existing: (*existing, memory))
    monkeypatch.setattr(verifier, "make_judge_verifier", lambda: CapturingVerifier())
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: calls.append(kwargs))

    job = verifier._ShadowJob(
        user_id="user-id",
        conversation_id="conversation-id",
        request=VerifyRequest("private question", "private answer", (source,)),
        memory_ids=("memory-id",),
    )
    verifier._process_shadow_job(job)

    assert len(seen_requests) == 1
    assert [item.kind for item in seen_requests[0].evidence] == ["document", "memory"]
    assert len(calls) == 1 and calls[0]["purpose"] == "verify"
    assert calls[0]["prompt_tokens"] == (
        len("private question") + len("private answer") + len("source evidence") + len("memory evidence") + 3
    ) // 4
    assert len(audits) == 1
    action, details = audits[0]
    assert action == "answer.verify.shadow"
    assert details["label"] == "contradicted"
    assert details["reason_code"] == "contradiction"
    assert details["evidence_count"] == 2
    serialized = json.dumps(details)
    assert "private question" not in serialized
    assert "private answer" not in serialized
    assert "source evidence" not in serialized
    assert "memory evidence" not in serialized


def test_shadow_metrics_count_source_and_memory_evidence_chars(monkeypatch):
    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(metrics, "record_llm_call", lambda **kwargs: recorded.append(kwargs))
    job = verifier._ShadowJob(
        user_id="user-id",
        conversation_id="conversation-id",
        request=VerifyRequest("질문", "답변", (VerifyEvidence("s1", "document", "출처"),)),
        memory_ids=("memory-id",),
    )
    evidence = (
        VerifyEvidence("s1", "document", "출처"),
        VerifyEvidence("m1", "memory", "기억"),
    )

    verifier._record_shadow_call(
        job, VerifyResult(status="supported", score=0.9), evidence, latency_ms=17
    )
    assert recorded[0]["prompt_tokens"] == (len("질문") + len("답변") + len("출처") + len("기억") + 3) // 4
    assert recorded[0]["purpose"] == "verify"
    assert recorded[0]["status"] == "ok"


def test_verifier_set_eval_runs_all_64_cases_with_explicit_injected_fake_adapter():
    cases = load_cases()
    report = run_cases(cases, FakeVerifier())
    assert report["case_count"] == 64
    assert len(report["rows"]) == 64
    assert set(row["gold"] for row in report["rows"]) == set(LABELS)
    assert all("question" not in row and "answer" not in row and "evidence" not in row for row in report["rows"])
