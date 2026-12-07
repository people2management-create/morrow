from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

import main as api
from app import config
from app.services import agent_loop
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult
from app.tools.builtin import build_registry


INSTRUCTION = (
    "도구 호출 한도에 도달했습니다. 더 이상 도구를 호출하지 말고, 지금까지의 도구 결과만으로 "
    "최종 답변을 한국어로 작성하세요. 실행하지 못한 항목이 있으면 답변에서 밝혀 주세요."
)
MARKUP = "<tool_call><function=web_search><parameter=query>검색어</parameter></function></tool_call>"
FALLBACK = "도구 결과를 정리하지 못했습니다. 한 번 더 구체적으로 물어봐 주세요."


@pytest.fixture(autouse=True)
def disable_audit_side_effects(monkeypatch):
    monkeypatch.setattr(agent_loop, "_audit", lambda *args, **kwargs: None)


def completion(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message = {"content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def tool_call(name: str, arguments: dict, call_id: str = "call_test") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def fake_json_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(200, json=handler(body), request=request)

    return httpx.MockTransport(dispatch)


def sse_body(*, content: list[str] | None = None, tool_calls: list[dict] | None = None) -> str:
    chunks = []
    for index, call in enumerate(tool_calls or []):
        fragment = {"index": index, **call}
        chunks.append({"choices": [{"delta": {"tool_calls": [fragment]}}]})
    for part in content or []:
        chunks.append({"choices": [{"delta": {"content": part}}]})
    return "".join(
        "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n" for chunk in chunks
    ) + "data: [DONE]\n\n"


def fake_sse_transport(handler):
    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = handler(body)
        return httpx.Response(
            200,
            text=sse_body(content=payload.get("content"), tool_calls=payload.get("tool_calls")),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    return httpx.MockTransport(dispatch)


def count_registry(executed: list[int]) -> ToolRegistry:
    class CountArgs(BaseModel):
        value: int

    def run(_ctx, args):
        executed.append(args["value"])
        return ToolResult(True, {"value": args["value"]}, "계산 완료")

    registry = ToolRegistry()
    registry.register(Tool("count_tool", "test", CountArgs.model_json_schema(), "read", run, CountArgs))
    return registry


def parse_sse(text: str) -> list[tuple[str, dict]]:
    output = []
    for block in text.strip().split("\n\n"):
        lines = block.splitlines()
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event:"))
        data = json.loads(next(line.removeprefix("data: ") for line in lines if line.startswith("data:")))
        output.append((event, data))
    return output


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "agent.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient) -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": "sanitize@example.com", "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_default_cap_requests_exactly_twelve_tools_in_four_four_four_batches(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    executed: list[int] = []
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) <= 3:
            offset = (len(requests) - 1) * 4
            return completion(tool_calls=[
                tool_call("count_tool", {"value": value}, f"call-{value}")
                for value in range(offset + 1, offset + 5)
            ])
        return completion("열두 건을 처리했습니다.")

    original_messages = [{"role": "user", "content": "열두 번 계산해줘"}]
    events = list(agent_loop.run_agent_loop(
        original_messages,
        ToolContext("test-user", "cap-12"),
        registry=count_registry(executed),
        transport=fake_json_transport(handler),
    ))

    assert executed == list(range(1, 13))
    assert len(requests) == 4
    assert all(request.get("tools") for request in requests[:3])
    final_request = requests[3]
    assert "tools" not in final_request and "tool_choice" not in final_request
    assert final_request["messages"][-1] == {"role": "user", "content": INSTRUCTION}
    assert sum(message.get("content") == INSTRUCTION for message in final_request["messages"]) == 1
    assert all(INSTRUCTION not in json.dumps(request["messages"], ensure_ascii=False) for request in requests[:3])
    assert original_messages == [{"role": "user", "content": "열두 번 계산해줘"}]
    assert next(event["data"]["answer"] for event in events if event["event"] == "complete") == "열두 건을 처리했습니다."


def test_smaller_cap_skips_overflow_and_adds_one_tool_free_instruction(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "3")
    executed: list[int] = []
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[
                tool_call("count_tool", {"value": value}, f"small-{value}") for value in range(1, 5)
            ])
        return completion("세 건만 실행했습니다.")

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "네 번 계산해줘"}],
        ToolContext("test-user", "cap-small"),
        registry=count_registry(executed),
        transport=fake_json_transport(handler),
    ))

    assert executed == [1, 2, 3]
    assert len(requests) == 2
    assert "tools" not in requests[1] and "tool_choice" not in requests[1]
    assert requests[1]["messages"][-1] == {"role": "user", "content": INSTRUCTION}
    assert sum(message.get("content") == INSTRUCTION for message in requests[1]["messages"]) == 1
    assert any(event.get("data", {}).get("status") == "skipped" for event in events)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("문장 그대로 유지\n```python\nprint('ok')\n```", "문장 그대로 유지\n```python\nprint('ok')\n```"),
        ("앞  <tool_call><function=web_search><parameter=query>값</parameter></function></tool_call>  뒤", "앞 뒤"),
        ("앞 <function_calls><function=web_search><parameter=query>검색</parameter></function></function_calls> 뒤 <tools>도구</tools>", "앞 뒤"),
        ("앞 <function=web_search>닫히지 않은 꼬리", "앞"),
        ("앞 <tool_call><function=web_search><parameter=query>중첩", "앞"),
        ("앞</tool_call>뒤", "앞 뒤"),
    ],
)
def test_strip_tool_markup_preserves_normal_text_code_and_removes_nested_or_unclosed_markup(raw, expected):
    assert agent_loop.strip_tool_call_markup(raw) == expected


def test_text_tool_call_decoder_remains_json_only_for_function_markup():
    registry = build_registry()
    assert agent_loop._decode_text_tool_call(MARKUP, registry) == []


def test_empty_sanitized_answer_without_tool_round_keeps_legacy_fallback(monkeypatch):
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        return completion(MARKUP)

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "검색해줘"}],
        ToolContext("test-user", "sanitize-no-tool"),
        registry=build_registry(),
        transport=fake_json_transport(handler),
    ))

    assert len(requests) == 1
    assert events[-1] == {"event": "fallback", "reason": "no_tool_calls"}


def test_nonstream_fake_model_markup_is_removed_after_tool_round(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    executed: list[int] = []
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[tool_call("count_tool", {"value": 1})])
        return completion(f"검색 결과를 확인했습니다. {MARKUP}")

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "검색해줘"}],
        ToolContext("test-user", "sanitize-nonstream"),
        registry=count_registry(executed),
        transport=fake_json_transport(handler),
    ))
    answer = next(event["data"]["answer"] for event in events if event["event"] == "complete")

    assert answer == "검색 결과를 확인했습니다."
    assert "<tool_call>" not in answer and "<function=" not in answer
    assert len(requests) == 2
    assert executed == [1]


def test_stream_fake_model_markup_clears_raw_text_before_clean_delta(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    executed: list[int] = []
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return {"tool_calls": [tool_call("count_tool", {"value": 1})]}
        return {"content": ["검색 결과를 확인했습니다. ", MARKUP]}

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "검색해줘"}],
        ToolContext("test-user", "sanitize-stream"),
        stream=True,
        registry=count_registry(executed),
        transport=fake_sse_transport(handler),
    ))

    clear_index = next(index for index, event in enumerate(events) if event["event"] == "clear")
    assert events[clear_index]["data"] == {"step": 1, "reason": "sanitize"}
    assert events[clear_index + 1] == {"event": "delta", "data": {"text": "검색 결과를 확인했습니다."}}
    assert events[-1]["event"] == "complete"
    assert events[-1]["data"]["answer"] == "검색 결과를 확인했습니다."


def test_empty_sanitized_answer_gets_one_tool_free_retry_with_instruction(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[tool_call("current_time", {})])
        if len(requests) == 2:
            return completion(MARKUP)
        return completion("재요청으로 정리한 답입니다.")

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "지금 몇 시야?"}],
        ToolContext("test-user", "sanitize-retry"),
        registry=build_registry(),
        transport=fake_json_transport(handler),
    ))

    assert len(requests) == 3
    retry = requests[2]
    assert "tools" not in retry and "tool_choice" not in retry
    assert retry["messages"][-1] == {"role": "user", "content": INSTRUCTION}
    assert sum(message.get("content") == INSTRUCTION for message in retry["messages"]) == 1
    assert next(event["data"]["answer"] for event in events if event["event"] == "complete") == "재요청으로 정리한 답입니다."


def test_retry_still_empty_uses_fixed_fallback_without_a_second_retry(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return completion(tool_calls=[tool_call("current_time", {})])
        return completion(MARKUP)

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "지금 몇 시야?"}],
        ToolContext("test-user", "sanitize-fallback"),
        registry=build_registry(),
        transport=fake_json_transport(handler),
    ))

    assert len(requests) == 3
    assert "tools" not in requests[2] and "tool_choice" not in requests[2]
    assert next(event["data"]["answer"] for event in events if event["event"] == "complete") == FALLBACK


def test_stream_empty_sanitized_answer_clears_before_single_nonstream_retry(monkeypatch):
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "12")
    requests: list[dict] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body.get("stream"):
            if any(message["role"] == "tool" for message in body["messages"]):
                return httpx.Response(
                    200,
                    text=sse_body(content=[MARKUP]),
                    headers={"content-type": "text/event-stream"},
                    request=request,
                )
            return httpx.Response(
                200,
                text=sse_body(tool_calls=[tool_call("current_time", {}, "retry-time")]),
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        return httpx.Response(200, json=completion("재요청 답변"), request=request)

    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "지금 몇 시야?"}],
        ToolContext("test-user", "sanitize-stream-retry"),
        stream=True,
        registry=build_registry(),
        transport=httpx.MockTransport(dispatch),
    ))

    clear_index = next(index for index, event in enumerate(events) if event["event"] == "clear")
    assert events[clear_index]["data"] == {"step": 1, "reason": "sanitize"}
    assert events[clear_index + 1] == {"event": "delta", "data": {"text": "재요청 답변"}}
    assert events[-1]["data"]["answer"] == "재요청 답변"
    assert len(requests) == 3 and requests[2]["stream"] is False
    assert "tools" not in requests[2] and "tool_choice" not in requests[2]
    assert requests[2]["messages"][-1] == {"role": "user", "content": INSTRUCTION}


def test_stream_cap_instruction_and_sanitized_answer_are_saved_cleanly(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)
    monkeypatch.setenv("AGENT_MODE", "auto")
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "1")
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    requests: list[dict] = []

    def handler(body):
        requests.append(body)
        if len(requests) == 1:
            return {"tool_calls": [tool_call("current_time", {}, "cap-time")]}
        return {"content": ["현재 시각을 확인했습니다. ", MARKUP]}

    monkeypatch.setattr(agent_loop, "MODEL_TRANSPORT", fake_sse_transport(handler))
    response = client.post("/api/chat/stream", headers=headers, json={"content": "지금 시각을 알려줘"})
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    clear_index = next(index for index, (name, _) in enumerate(events) if name == "clear")
    assert events[clear_index][1] == {"step": 1, "reason": "sanitize"}
    assert events[clear_index + 1] == ("delta", {"text": "현재 시각을 확인했습니다."})
    done = next(data["message"] for name, data in events if name == "done")
    assert done["content"] == "현재 시각을 확인했습니다."
    assert "<tool_call>" not in done["content"] and "<function=" not in done["content"]
    assert len(requests) == 2
    final_request = requests[1]
    assert "tools" not in final_request and "tool_choice" not in final_request
    assert final_request["messages"][-1] == {"role": "user", "content": INSTRUCTION}
    assert sum(message.get("content") == INSTRUCTION for message in final_request["messages"]) == 1

    conversation_id = next(data["conversation_id"] for name, data in events if name == "meta")
    saved = client.get(f"/api/conversations/{conversation_id}/messages", headers=headers).json()
    assert saved[-1]["content"] == "현재 시각을 확인했습니다."
    assert all(INSTRUCTION not in item["content"] for item in saved)
    assert names[-1] == "done"
