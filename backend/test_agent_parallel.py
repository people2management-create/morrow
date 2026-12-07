from __future__ import annotations

import json
import threading
import time

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app import config
from app.services import agent_loop
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult


class ValueArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int = Field(ge=0)


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def completion(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message = {"content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


def tool_call(name: str, value: int | None, call_id: str) -> dict:
    arguments = {} if value is None else {"value": value}
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def transport_for(calls: list[dict], requests: list[dict]):
    request_count = 0

    def dispatch(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        requests.append(json.loads(request.content))
        payload = completion(tool_calls=calls) if request_count == 1 else completion("완료했습니다.")
        return httpx.Response(200, json=payload, request=request)

    return httpx.MockTransport(dispatch)


def registry_for(*tools: Tool) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry


def execute_calls(
    monkeypatch,
    calls: list[dict],
    registry: ToolRegistry,
    *,
    concurrency: int = 1,
    audit_threads: list[int] | None = None,
):
    monkeypatch.setenv("OPENAI_API_BASE", "http://fake-model.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", str(concurrency))
    audits: list[tuple[str, dict]] = []
    requests: list[dict] = []

    def collect_audit(_user, action, details):
        audits.append((action, details))
        if audit_threads is not None:
            audit_threads.append(threading.get_ident())

    monkeypatch.setattr(agent_loop, "_audit", collect_audit)
    events = list(agent_loop.run_agent_loop(
        [{"role": "user", "content": "테스트 요청"}],
        ToolContext("test-user", "test-conversation"),
        registry=registry,
        transport=transport_for(calls, requests),
    ))
    return events, audits, requests


def test_concurrency_config_is_bounded_and_defaults_to_one(monkeypatch):
    monkeypatch.delenv("AGENT_TOOL_CONCURRENCY", raising=False)
    assert config.agent_tool_concurrency() == 1
    for raw, expected in [("1", 1), ("3", 3), ("8", 8), ("0", 1), ("9", 8), ("invalid", 1)]:
        monkeypatch.setenv("AGENT_TOOL_CONCURRENCY", raw)
        assert config.agent_tool_concurrency() == expected


def test_concurrency_one_characterizes_read_event_message_record_and_audit_order(monkeypatch):
    ran: list[int] = []

    def run(_ctx, args):
        ran.append(args["value"])
        return ToolResult(True, {"value": args["value"]}, f"결과 {args['value']}")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    calls = [tool_call("read_value", value, f"read-{value}") for value in (1, 2, 3)]
    events, audits, requests = execute_calls(monkeypatch, calls, registry_for(tool))

    tool_events = [(event["event"], event.get("data", {}).get("id")) for event in events if event["event"] in {"tool_call", "tool_result"}]
    assert tool_events == [
        ("tool_call", "read-1"), ("tool_result", "read-1"),
        ("tool_call", "read-2"), ("tool_result", "read-2"),
        ("tool_call", "read-3"), ("tool_result", "read-3"),
    ]
    assert ran == [1, 2, 3]
    records = [event["record"] for event in events if event["event"] == "tool_result"]
    assert [record["tool"] for record in records] == ["read_value"] * 3
    assert [record["call_id"] for record in records] == ["read-1", "read-2", "read-3"]
    assert [action for action, _ in audits] == [
        "tool.invoked", "tool.completed", "tool.invoked", "tool.completed", "tool.invoked", "tool.completed",
    ]
    assert [details["index"] for action, details in audits if action == "tool.invoked"] == [0, 1, 2]
    complete = next(event["data"] for event in events if event["event"] == "complete")
    assert [record["call_id"] for record in complete["tool_records"]] == ["read-1", "read-2", "read-3"]
    assert [message["tool_call_id"] for message in requests[1]["messages"] if message["role"] == "tool"] == ["read-1", "read-2", "read-3"]


def test_concurrency_one_characterizes_cap_overflow_and_skipped_record(monkeypatch):
    ran: list[int] = []

    def run(_ctx, args):
        ran.append(args["value"])
        return ToolResult(True, args, "계산 완료")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "1")
    calls = [tool_call("read_value", 1, "allowed"), tool_call("read_value", 2, "skipped")]
    events, audits, _requests = execute_calls(monkeypatch, calls, registry_for(tool))

    results = [event["data"] for event in events if event["event"] == "tool_result"]
    assert ran == [1]
    assert [(item["id"], item["status"]) for item in results] == [("allowed", "ok"), ("skipped", "skipped")]
    assert [record["status"] for record in next(event["data"] for event in events if event["event"] == "complete")["tool_records"]] == ["ok", "skipped"]
    cap = [details for action, details in audits if action == "agent.tool_cap_reached"]
    assert cap == [{"conversation_id": "test-conversation", "max_tool_calls": 1, "executed_tool_calls": 1}]


def test_concurrency_one_characterizes_repeated_call_short_circuit(monkeypatch):
    ran: list[int] = []

    def run(_ctx, args):
        ran.append(args["value"])
        return ToolResult(True, args, "계산 완료")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    calls = [
        tool_call("read_value", 4, "first"),
        tool_call("read_value", 4, "repeat"),
        tool_call("read_value", 5, "not-run"),
    ]
    events, audits, _requests = execute_calls(monkeypatch, calls, registry_for(tool))

    results = [event["data"] for event in events if event["event"] == "tool_result"]
    assert ran == [4]
    assert [(item["id"], item["status"]) for item in results] == [("first", "ok"), ("repeat", "denied")]
    assert [details["index"] for action, details in audits if action == "tool.invoked"] == [0, 1]
    assert "반복" in next(event["data"]["answer"] for event in events if event["event"] == "complete")


def test_concurrency_one_characterizes_argument_validation_error(monkeypatch):
    ran: list[int] = []

    def run(_ctx, args):
        ran.append(args["value"])
        return ToolResult(True, args, "계산 완료")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    events, audits, _requests = execute_calls(monkeypatch, [tool_call("read_value", -1, "invalid")], registry_for(tool))

    result = next(event["data"] for event in events if event["event"] == "tool_result")
    assert ran == []
    assert result["status"] == "error" and result["ok"] is False
    assert result["summary"] == "도구 인자가 올바르지 않습니다."
    assert [action for action, _ in audits] == ["tool.invoked", "tool.failed"]


def test_concurrency_one_characterizes_timeout_isolation(monkeypatch):
    def run(_ctx, args):
        time.sleep(0.04)
        return ToolResult(True, args, "늦은 결과")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    monkeypatch.setattr(agent_loop, "_agent_tool_timeout", lambda: 0.005)
    events, audits, _requests = execute_calls(monkeypatch, [tool_call("read_value", 1, "timeout")], registry_for(tool))

    result = next(event["data"] for event in events if event["event"] == "tool_result")
    assert result["status"] == "timeout" and result["ok"] is False
    assert "시간이 제한" in result["summary"]
    assert [action for action, _ in audits] == ["tool.invoked", "tool.failed"]


def test_concurrency_one_characterizes_approval_pending_event_and_audit_order(monkeypatch):
    called: list[int] = []

    def run(_ctx, args):
        called.append(args["value"])
        return ToolResult(False, {}, "run은 사용하면 안 됩니다.")

    def request_approval(_ctx, args):
        called.append(args["value"])
        return ToolResult(
            True,
            {"status": "approval_pending"},
            "승인 대기 요청을 만들었습니다.",
            approval_id="approval-test",
            approval_kind="test.write",
            approval_preview={"label": "테스트", "requires_review": True},
        )

    tool = Tool("write_value", "test write", ValueArgs.model_json_schema(), "write", run, ValueArgs, request_approval)
    events, audits, _requests = execute_calls(
        monkeypatch,
        [tool_call("write_value", 7, "approval-call")],
        registry_for(tool),
    )

    names = [event["event"] for event in events]
    assert names.index("approval_required") < names.index("tool_result")
    result = next(event["data"] for event in events if event["event"] == "tool_result")
    assert called == [7]
    assert result["status"] == "approval_pending"
    assert result["approval"]["approval_id"] == "approval-test"
    assert [action for action, _ in audits] == ["tool.invoked", "tool.approval_pending"]


def test_three_slow_reads_overlap_but_results_messages_and_audits_stay_in_call_order(monkeypatch):
    def run_scenario(concurrency: int):
        state_lock = threading.Lock()
        active = 0
        peak_active = 0

        def run(_ctx, args):
            nonlocal active, peak_active
            with state_lock:
                active += 1
                peak_active = max(peak_active, active)
            try:
                time.sleep(0.12)
                return ToolResult(True, {"value": args["value"]}, f"결과 {args['value']}")
            finally:
                with state_lock:
                    active -= 1

        tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
        calls = [tool_call("read_value", value, f"call-{value}") for value in (1, 2, 3)]
        audit_threads: list[int] = []
        started = time.monotonic()
        events, audits, requests = execute_calls(
            monkeypatch, calls, registry_for(tool), concurrency=concurrency, audit_threads=audit_threads,
        )
        return time.monotonic() - started, peak_active, events, audits, requests, audit_threads

    serial = run_scenario(1)
    parallel = run_scenario(3)
    serial_time, serial_peak, serial_events, serial_audits, serial_requests, _serial_audit_threads = serial
    parallel_time, parallel_peak, parallel_events, parallel_audits, parallel_requests, parallel_audit_threads = parallel

    assert serial_peak == 1
    assert parallel_peak == 3
    assert parallel_time < serial_time * 0.75
    for events in (serial_events, parallel_events):
        assert [event["data"]["id"] for event in events if event["event"] == "tool_call"] == ["call-1", "call-2", "call-3"]
        assert [event["data"]["id"] for event in events if event["event"] == "tool_result"] == ["call-1", "call-2", "call-3"]
        complete = next(event["data"] for event in events if event["event"] == "complete")
        assert [record["call_id"] for record in complete["tool_records"]] == ["call-1", "call-2", "call-3"]
    for requests in (serial_requests, parallel_requests):
        tool_messages = [message for message in requests[1]["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in tool_messages] == ["call-1", "call-2", "call-3"]
        assert [json.loads(message["content"])["result"]["value"] for message in tool_messages] == [1, 2, 3]
    for audits in (serial_audits, parallel_audits):
        assert [details["call_id"] for action, details in audits if action == "tool.invoked"] == ["call-1", "call-2", "call-3"]
        assert [details["call_id"] for action, details in audits if action == "tool.completed"] == ["call-1", "call-2", "call-3"]
    assert set(parallel_audit_threads) == {threading.get_ident()}
    assert len(serial_events) != 0 and len(parallel_events) != 0


def test_calendar_read_is_a_barrier_and_untrusted_context_reaches_following_write(monkeypatch):
    lock = threading.Lock()
    active: set[str] = set()
    calendar_overlap = False
    peak_readers = 0
    approval_contexts: list[bool] = []

    def make_read(name: str, *, untrusted_value: int | None = None):
        def run(ctx, args):
            nonlocal calendar_overlap, peak_readers
            value = args["value"]
            label = f"{name}-{value}"
            with lock:
                if name == "calendar_list_events" and active:
                    calendar_overlap = True
                if name != "calendar_list_events" and any(item.startswith("calendar_list_events-") for item in active):
                    calendar_overlap = True
                active.add(label)
                if name != "calendar_list_events":
                    peak_readers = max(peak_readers, sum(not item.startswith("calendar_list_events-") for item in active))
            try:
                time.sleep(0.05)
                return ToolResult(
                    True,
                    {"name": name, "value": value},
                    f"{name} {value}",
                    untrusted=value == untrusted_value,
                )
            finally:
                with lock:
                    active.remove(label)
        return run

    read_tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", make_read("read_value", untrusted_value=1), ValueArgs)
    calendar_tool = Tool("calendar_list_events", "calendar read", ValueArgs.model_json_schema(), "read", make_read("calendar_list_events"), ValueArgs)

    def write_run(_ctx, _args):
        raise AssertionError("write handler must not run before approval")

    def request_approval(ctx, args):
        approval_contexts.append(ctx.untrusted_seen)
        return ToolResult(
            True,
            {"status": "approval_pending", "value": args["value"]},
            "승인 대기",
            approval_id="barrier-approval",
            approval_kind="test.write",
            approval_preview={"label": "테스트", "requires_review": True},
        )

    write_tool = Tool("write_value", "test write", ValueArgs.model_json_schema(), "write", write_run, ValueArgs, request_approval)
    calls = [
        tool_call("read_value", 1, "before-a"),
        tool_call("read_value", 2, "before-b"),
        tool_call("calendar_list_events", 3, "calendar"),
        tool_call("write_value", 4, "write"),
        tool_call("read_value", 5, "after-a"),
        tool_call("read_value", 6, "after-b"),
    ]
    events, audits, requests = execute_calls(
        monkeypatch,
        calls,
        registry_for(read_tool, calendar_tool, write_tool),
        concurrency=3,
    )

    assert calendar_overlap is False
    assert peak_readers == 2
    assert approval_contexts == [True]
    results = [event["data"]["id"] for event in events if event["event"] == "tool_result"]
    assert results == ["before-a", "before-b", "calendar", "write", "after-a", "after-b"]
    assert [message["tool_call_id"] for message in requests[1]["messages"] if message["role"] == "tool"] == results
    assert [details["call_id"] for action, details in audits if action == "tool.invoked"] == results


def test_parallel_timeout_and_exception_are_isolated_per_call(monkeypatch):
    def run(_ctx, args):
        if args["value"] == 1:
            time.sleep(0.25)
            return ToolResult(True, args, "시간 초과 예정")
        if args["value"] == 2:
            raise RuntimeError("fake read failure")
        return ToolResult(True, args, "정상 결과")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    monkeypatch.setattr(agent_loop, "_agent_tool_timeout", lambda: 0.12)
    events, audits, requests = execute_calls(
        monkeypatch,
        [tool_call("read_value", value, f"isolated-{value}") for value in (1, 2, 3)],
        registry_for(tool),
        concurrency=3,
    )

    results = [event["data"] for event in events if event["event"] == "tool_result"]
    assert [(item["id"], item["status"]) for item in results] == [
        ("isolated-1", "timeout"), ("isolated-2", "error"), ("isolated-3", "ok"),
    ]
    assert [record["call_id"] for record in [event["record"] for event in events if event["event"] == "tool_result"]] == [
        "isolated-1", "isolated-2", "isolated-3",
    ]
    tool_messages = [message for message in requests[1]["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == ["isolated-1", "isolated-2", "isolated-3"]
    assert [details["call_id"] for action, details in audits if action == "tool.failed"] == ["isolated-1", "isolated-2"]


def test_parallel_call_cap_is_precomputed_and_overflow_is_skipped(monkeypatch):
    ran: list[int] = []

    def run(_ctx, args):
        ran.append(args["value"])
        time.sleep(0.02)
        return ToolResult(True, args, "계산 완료")

    tool = Tool("read_value", "test read", ValueArgs.model_json_schema(), "read", run, ValueArgs)
    monkeypatch.setenv("AGENT_MAX_TOOL_CALLS", "2")
    calls = [tool_call("read_value", value, f"cap-{value}") for value in (1, 2, 3)]
    events, audits, _requests = execute_calls(monkeypatch, calls, registry_for(tool), concurrency=3)

    assert sorted(ran) == [1, 2]
    assert [(event["data"]["id"], event["data"]["status"]) for event in events if event["event"] == "tool_result"] == [
        ("cap-1", "ok"), ("cap-2", "ok"), ("cap-3", "skipped"),
    ]
    assert [details for action, details in audits if action == "agent.tool_cap_reached"] == [
        {"conversation_id": "test-conversation", "max_tool_calls": 2, "executed_tool_calls": 2},
    ]
