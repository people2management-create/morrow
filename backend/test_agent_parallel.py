import json
import time
import httpx
from pydantic import BaseModel

from app import config
from app.services import agent_loop
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult


class ValueArgs(BaseModel):
    value: int


def _completion(*, tool_calls=None, content=""):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def _call(name, value):
    return {
        "id": f"call-{value}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps({"value": value})},
    }


def _transport():
    requests = []

    def handler(request: httpx.Request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, json=_completion(tool_calls=[_call("slow_read", i) for i in range(3)]), request=request)
        return httpx.Response(200, json=_completion(content="완료"), request=request)

    return httpx.MockTransport(handler)


def _run(monkeypatch, concurrency):
    monkeypatch.setenv("OPENAI_API_BASE", "http://model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", str(concurrency))
    active = {"now": 0, "max": 0}

    def slow(ctx, args):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        time.sleep(0.08)
        active["now"] -= 1
        return ToolResult(True, {"value": args["value"]}, f"결과 {args['value']}")

    registry = ToolRegistry()
    registry.register(Tool("slow_read", "test", ValueArgs.model_json_schema(), "read", slow, ValueArgs))
    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "세 개를 읽어줘"}],
        ToolContext("user", "conversation"),
        registry=registry,
        transport=_transport(),
    ))
    return events, active["max"]


def test_adjacent_read_tools_parallelize_with_deterministic_events(monkeypatch):
    serial_events, serial_max = _run(monkeypatch, 1)
    parallel_events, parallel_max = _run(monkeypatch, 3)

    serial_calls = [event["data"]["id"] for event in serial_events if event["event"] == "tool_call"]
    parallel_calls = [event["data"]["id"] for event in parallel_events if event["event"] == "tool_call"]
    serial_results = [event["data"]["id"] for event in serial_events if event["event"] == "tool_result"]
    parallel_results = [event["data"]["id"] for event in parallel_events if event["event"] == "tool_result"]
    assert serial_calls == parallel_calls == ["call-0", "call-1", "call-2"]
    assert serial_results == parallel_results == ["call-0", "call-1", "call-2"]
    assert serial_max == 1
    assert parallel_max == 3
    assert next(event["data"]["answer"] for event in parallel_events if event["event"] == "complete") == "완료"


def test_agent_tool_concurrency_is_bounded_and_defaults_to_serial(monkeypatch):
    monkeypatch.delenv("AGENT_TOOL_CONCURRENCY", raising=False)
    assert config.agent_tool_concurrency() == 1
    monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", "8")
    assert config.agent_tool_concurrency() == 8
    monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", "0")
    assert config.agent_tool_concurrency() == 1
    monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", "99")
    assert config.agent_tool_concurrency() == 8
