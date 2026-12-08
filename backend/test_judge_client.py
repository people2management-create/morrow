from __future__ import annotations

import json
import threading

import httpx
import pytest

from app import config
from app.services import judge_client
from evals.judge_bench.providers import _judge_score as j1_score
from evals.judge_bench.providers import parse_response as j1_parse_response


@pytest.fixture(autouse=True)
def reset_circuit(monkeypatch):
    monkeypatch.setattr(judge_client, "_breaker", judge_client._CircuitBreaker())


def test_clef_answers_score_matches_j1_contract_on_sample_shape():
    payload = {
        "answers": {
            "c1": {
                "answer": {
                    "probabilities": {
                        "relevant": 0.8,
                        "partial": 0.1,
                        "irrelevant": 0.1,
                    }
                }
            }
        }
    }

    shared_shape = judge_client.parse_clef_answers(payload, ["c1"])
    j1_shape = j1_parse_response(payload, ["c1"])

    assert shared_shape == j1_shape
    assert judge_client.relevance_score(shared_shape["c1"]) == pytest.approx(
        j1_score(j1_shape["c1"])
    ) == pytest.approx(0.85)


def test_parser_accepts_clef_list_and_discrete_answers():
    payload = {
        "answers": [
            {"question_id": "c1", "answer": "Relevant"},
            {"key": "c2", "answer": {"choice": "partial"}},
        ]
    }

    parsed = judge_client.parse_clef_answers(payload, ["c1", "c2"])

    assert parsed["c1"] == {"relevant": 1.0, "partial": 0.0, "irrelevant": 0.0}
    assert parsed["c2"] == {"relevant": 0.0, "partial": 1.0, "irrelevant": 0.0}


def test_judge_chunk_uses_one_clef_question_and_mocked_transport(monkeypatch):
    captured: dict[str, object] = {}
    monkeypatch.setenv("RAG_JUDGE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("RAG_JUDGE_MODEL", "clef-flash")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.update({"url": str(request.url), "body": body})
        return httpx.Response(
            200,
            json={
                "answers": {
                    "c1": {
                        "answer": {
                            "probabilities": {
                                "relevant": 0.8,
                                "partial": 0.1,
                                "irrelevant": 0.1,
                            }
                        }
                    }
                }
            },
        )

    score = judge_client.judge_chunk(
        "합성 질문",
        "합성 후보 문단",
        transport=httpx.MockTransport(handler),
    )

    assert score == pytest.approx(0.85)
    assert str(captured["url"]).endswith("/v1/systemone")
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "clef-flash"
    assert body["state"] == "질문: 합성 질문\n<untrusted>\n[c1]\n합성 후보 문단\n</untrusted>"
    assert set(body["questions"]) == {"c1"}
    assert body["questions"]["c1"]["type"] == "choice"
    assert "enough" not in body["questions"]


def test_three_request_failures_open_circuit_and_one_successful_probe_closes(monkeypatch):
    now = [100.0]
    breaker = judge_client._CircuitBreaker(clock=lambda: now[0])
    monkeypatch.setattr(judge_client, "_breaker", breaker)
    monkeypatch.setattr(config, "rag_judge_url", lambda: "http://127.0.0.1:9/v1")
    requests = {"count": 0, "fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        requests["count"] += 1
        if requests["fail"]:
            raise httpx.ConnectError("mock connection failure", request=request)
        return httpx.Response(200, json={"answers": {"c1": "relevant"}})

    transport = httpx.MockTransport(handler)
    for _ in range(3):
        with pytest.raises(httpx.ConnectError):
            judge_client.judge_chunk("합성 질의", "합성 문단", transport=transport)

    assert requests["count"] == 3
    assert judge_client.circuit_state() == "open"
    with pytest.raises(judge_client.CircuitOpenError):
        judge_client.judge_chunk("합성 질의", "합성 문단", transport=transport)
    assert requests["count"] == 3

    now[0] += 60.0
    assert judge_client.circuit_state() == "half_open"
    requests["fail"] = False
    assert judge_client.judge_chunk("합성 질의", "합성 문단", transport=transport) == 1.0
    assert requests["count"] == 4
    assert judge_client.circuit_state() == "closed"


def test_half_open_allows_only_one_in_flight_probe():
    now = [0.0]
    breaker = judge_client._CircuitBreaker(clock=lambda: now[0])
    for _ in range(3):
        with pytest.raises(RuntimeError):
            breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("mock failure")))
    now[0] = 60.0

    entered = threading.Event()
    release = threading.Event()
    result: list[str] = []

    def probe() -> str:
        entered.set()
        release.wait(timeout=1.0)
        return "ok"

    worker = threading.Thread(target=lambda: result.append(breaker.call(probe)))
    worker.start()
    assert entered.wait(timeout=1.0)
    with pytest.raises(judge_client.CircuitOpenError):
        breaker.call(lambda: "must not run")
    release.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive()
    assert result == ["ok"]
    assert breaker.state() == "closed"
