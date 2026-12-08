from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app.database import init_db
from app.routers import system
from app.services import agent_loop, llm_fallback
from app.shared import _model_request, call_model, stream_model
from app.tools.base import ToolRegistry


@pytest.fixture

def fake_clock_and_breaker(monkeypatch):
    now = [0.0]
    breaker = llm_fallback._CircuitBreaker(clock=lambda: now[0])
    monkeypatch.setattr(llm_fallback, "_breaker", breaker)
    return now, breaker


def configure_models(monkeypatch, *, failures: int = 2, cooldown: int = 5) -> None:
    monkeypatch.setenv("OPENAI_API_BASE", "https://primary.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "primary-key")
    monkeypatch.setenv("OPENAI_MODEL", "primary-chat")
    monkeypatch.setenv("LLM_FALLBACK_API_BASE", "https://fallback.example/v1")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-chat")
    monkeypatch.setenv("LLM_FALLBACK_API_KEY", "fallback-key")
    monkeypatch.setenv("LLM_FALLBACK_FAILURES", str(failures))
    monkeypatch.setenv("LLM_FALLBACK_COOLDOWN_SECONDS", str(cooldown))


def status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://primary.example/v1/chat/completions")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError("synthetic response", request=request, response=response)


def completion(request: httpx.Request, content: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 2}},
        request=request,
    )


def test_unconfigured_fallback_preserves_the_legacy_request(monkeypatch):
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:8181/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "primary-key")
    monkeypatch.setenv("OPENAI_MODEL", "primary-chat")
    for name in (
        "LLM_FALLBACK_API_BASE",
        "LLM_FALLBACK_MODEL",
        "LLM_FALLBACK_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    messages = [{"role": "user", "content": "hello"}]
    legacy = _model_request(messages)
    opt_in_path = _model_request(messages, allow_fallback=True)

    assert isinstance(legacy, tuple)
    assert isinstance(opt_in_path, tuple)
    assert opt_in_path == legacy
    assert legacy == (
        "http://127.0.0.1:8181/v1/chat/completions",
        {"Authorization": "Bearer primary-key"},
        {"model": "primary-chat", "messages": messages, "temperature": 0.4},
    )


def test_primary_failures_open_circuit_and_record_the_fallback_model(
    monkeypatch, fake_clock_and_breaker, isolated_database
):
    configure_models(monkeypatch, failures=2)
    init_db()
    requests: list[tuple[str, dict]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.host, body))
        if request.url.host == "primary.example":
            return httpx.Response(503, json={"error": "unavailable"}, request=request)
        return completion(request, "fallback answer")

    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        monkeypatch.setattr("app.shared.httpx.post", client.post)
        messages = [{"role": "user", "content": "synthetic prompt"}]
        assert call_model(messages) is None
        assert call_model(messages) is None
        assert call_model(messages) == "fallback answer"

    assert [host for host, _ in requests] == [
        "primary.example",
        "primary.example",
        "fallback.example",
    ]
    from app.database import get_db

    with get_db() as conn:
        model, status = conn.execute(
            "SELECT model,status FROM llm_calls ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert (model, status) == ("fallback-chat", "ok")
    assert requests[-1][1]["model"] == "fallback-chat"


def test_four_xx_does_not_count_as_a_circuit_failure(monkeypatch, fake_clock_and_breaker):
    configure_models(monkeypatch, failures=1)
    route = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert route is not None

    llm_fallback.record_result(route, error=status_error(400))

    assert llm_fallback.circuit_state() == "closed"
    next_route = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert next_route is not None and not next_route.is_fallback


def test_half_open_allows_exactly_one_probe_and_recovers_concurrently(
    monkeypatch, fake_clock_and_breaker
):
    now, breaker = fake_clock_and_breaker
    configure_models(monkeypatch, failures=1, cooldown=5)
    first = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert first is not None
    llm_fallback.record_result(first, error=status_error(503))
    assert breaker.state() == "open"

    now[0] = 6.0
    with ThreadPoolExecutor(max_workers=12) as pool:
        routes = list(
            pool.map(
                lambda _: llm_fallback.select_route(
                    primary_base="https://primary.example/v1",
                    primary_model="primary-chat",
                    primary_api_key="primary-key",
                    has_images=False,
                ),
                range(12),
            )
        )

    selected = [route for route in routes if route is not None]
    probes = [route for route in selected if route.probe]
    assert len(probes) == 1
    assert sum(route.is_fallback for route in selected) == 11
    assert breaker.state() == "half_open"

    llm_fallback.record_result(probes[0])
    assert breaker.state() == "closed"
    recovered = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert recovered is not None and not recovered.is_fallback and not recovered.probe


def test_agent_loop_uses_the_fallback_model_after_primary_failure(monkeypatch, fake_clock_and_breaker):
    configure_models(monkeypatch, failures=1)
    seen: list[tuple[str, dict, str | None]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.host, body, request.headers.get("authorization")))
        if request.url.host == "primary.example":
            return httpx.Response(503, json={}, request=request)
        return completion(request, "agent fallback")

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            agent_loop._request_completion(client, messages, ToolRegistry(), stream=False)
        result = agent_loop._request_completion(client, messages, ToolRegistry(), stream=False)

    assert result["content"] == "agent fallback"
    assert [host for host, _, _ in seen] == ["primary.example", "fallback.example"]
    assert seen[-1][1]["model"] == "fallback-chat"
    assert seen[-1][2] == "Bearer fallback-key"


def test_image_requests_never_route_to_the_fallback(monkeypatch, fake_clock_and_breaker, tmp_path):
    configure_models(monkeypatch, failures=1)
    hosts: list[str] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(503, json={}, request=request)

    image_path = tmp_path / "synthetic.png"
    image_path.write_bytes(b"synthetic image bytes")
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        monkeypatch.setattr("app.shared.httpx.post", client.post)
        messages = [{"role": "user", "content": "describe"}]
        assert call_model(messages) is None
        assert call_model(messages, [image_path]) is None

    assert hosts == ["primary.example", "primary.example"]
    assert llm_fallback.circuit_state() == "open"


def test_streaming_failure_is_not_retried_inline_but_next_call_uses_fallback(
    monkeypatch, fake_clock_and_breaker
):
    configure_models(monkeypatch, failures=1)
    hosts: list[str] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "primary.example":
            return httpx.Response(503, json={}, request=request)
        return httpx.Response(
            200,
            content=(
                b'data: {"choices":[{"delta":{"content":"fallback"}}]}\n\n'
                b"data: [DONE]\n\n"
            ),
            request=request,
        )

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        monkeypatch.setattr("app.shared.httpx.stream", client.stream)
        with pytest.raises(httpx.HTTPStatusError):
            list(stream_model(messages))
        assert list(stream_model(messages)) == ["fallback"]

    assert hosts == ["primary.example", "fallback.example"]


def test_health_only_reports_safe_fallback_state(monkeypatch, fake_clock_and_breaker):
    monkeypatch.setenv("LLM_FALLBACK_API_BASE", "https://user:embedded-secret@fallback.example/v1")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-chat")
    monkeypatch.setenv("LLM_FALLBACK_API_KEY", "fallback-secret")
    monkeypatch.setattr(system, "model_configured", lambda: True)
    monkeypatch.setattr(system.search_providers, "selected_providers", lambda: [])
    monkeypatch.setattr(system, "circuit_state", lambda: "closed")
    monkeypatch.setattr(system, "vector_store_available", lambda: False)
    monkeypatch.setattr(system, "llm_fallback_circuit_state", lambda: "open")

    result = system.health()
    serialized = json.dumps(result)

    assert result["llm_fallback"] == {"configured": True, "state": "open"}
    assert "fallback.example" not in serialized
    assert "embedded-secret" not in serialized
    assert "fallback-secret" not in serialized


def test_agent_loop_streaming_uses_fallback_after_primary_failure(
    monkeypatch, fake_clock_and_breaker
):
    configure_models(monkeypatch, failures=1)
    seen: list[tuple[str, dict]] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.host, body))
        if request.url.host == "primary.example":
            return httpx.Response(503, json={}, request=request)
        return httpx.Response(
            200,
            content=(
                b'data: {"choices":[{"delta":{"content":"agent fallback"}}]}\n\n'
                b"data: [DONE]\n\n"
            ),
            request=request,
        )

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            list(agent_loop._request_stream_completion(client, messages, ToolRegistry()))
        events = list(agent_loop._request_stream_completion(client, messages, ToolRegistry()))

    assert [host for host, _ in seen] == ["primary.example", "fallback.example"]
    assert seen[-1][1]["model"] == "fallback-chat"
    assert any(event.get("event") == "delta" for event in events)
    assert events[-1]["event"] == "complete"


def test_partial_stream_disconnect_does_not_retry_the_same_turn(
    monkeypatch, fake_clock_and_breaker
):
    configure_models(monkeypatch, failures=1)
    hosts: list[str] = []

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise httpx.ReadError("synthetic stream disconnect")

    def dispatch(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, stream=BrokenStream(), request=request)

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        monkeypatch.setattr("app.shared.httpx.stream", client.stream)
        iterator = stream_model(messages)
        assert next(iterator) == "partial"
        with pytest.raises(httpx.ReadError):
            next(iterator)

    assert hosts == ["primary.example"]
    assert llm_fallback.circuit_state() == "open"


def test_cancelled_half_open_stream_is_neutral_and_releases_probe(
    monkeypatch, fake_clock_and_breaker
):
    now, breaker = fake_clock_and_breaker
    configure_models(monkeypatch, failures=1, cooldown=5)
    initial = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert initial is not None
    llm_fallback.record_result(initial, error=status_error(503))
    now[0] = 6.0

    def dispatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"probe"}}]}\n\n',
            request=request,
        )

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        monkeypatch.setattr("app.shared.httpx.stream", client.stream)
        iterator = stream_model(messages)
        assert next(iterator) == "probe"
        iterator.close()

    assert breaker.state() == "half_open"
    retry = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert retry is not None and retry.probe


def test_cancelled_agent_stream_does_not_recover_half_open_breaker(
    monkeypatch, fake_clock_and_breaker
):
    now, breaker = fake_clock_and_breaker
    configure_models(monkeypatch, failures=1, cooldown=5)
    initial = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert initial is not None
    llm_fallback.record_result(initial, error=status_error(503))
    now[0] = 6.0

    def dispatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"probe"}}]}\n\n',
            request=request,
        )

    messages = [{"role": "user", "content": "hello"}]
    with httpx.Client(transport=httpx.MockTransport(dispatch)) as client:
        iterator = agent_loop._request_stream_completion(client, messages, ToolRegistry())
        assert next(iterator)["event"] == "delta"
        iterator.close()

    assert breaker.state() == "half_open"
    retry = llm_fallback.select_route(
        primary_base="https://primary.example/v1",
        primary_model="primary-chat",
        primary_api_key="primary-key",
        has_images=False,
    )
    assert retry is not None and retry.probe
