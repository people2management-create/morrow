from __future__ import annotations

import copy
import json
import logging
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

from app import config
from app.shared import _model_request, audit
from app.database import get_db
from app.services import llm_fallback
from app.services.untrusted import detect as detect_injection
from app.services.untrusted import source_for_tool, source_kind_for_tool, text_leaves, wrap_value
from app.services import param_guard
from app.tools.base import ToolContext, ToolRegistry, ToolResult
from app.tools.builtin import build_registry, sanitize_tool_args, summarize_tool_args

logger = logging.getLogger("morrow.agent")
MAX_TOOL_CALLS_PER_BATCH = 8
NO_TOOL_INSTRUCTION = (
    "도구 호출 한도에 도달했습니다. 더 이상 도구를 호출하지 말고, 지금까지의 도구 결과만으로 "
    "최종 답변을 한국어로 작성하세요. 실행하지 못한 항목이 있으면 답변에서 밝혀 주세요."
)
EMPTY_TOOL_ANSWER_FALLBACK = "도구 결과를 정리하지 못했습니다. 한 번 더 구체적으로 물어봐 주세요."
_TOOL_MARKUP_TAG = re.compile(
    r"<(?P<closing>/)?(?P<tag>tool_call|function_calls|tools|function|parameter)(?:=(?P<value>[^<>]*))?\s*>"
)
# Injectable transport seam for deterministic tests. Production leaves this as None.
MODEL_TRANSPORT: httpx.BaseTransport | None = None


def strip_tool_call_markup(text: str) -> str:
    """Remove XML-like tool-call blocks without interpreting them as tool requests."""
    spans: list[tuple[int, int]] = []
    stack: list[str] = []
    region_start: int | None = None

    for match in _TOOL_MARKUP_TAG.finditer(text):
        tag = match.group("tag")
        value = match.group("value")
        closing = bool(match.group("closing"))
        if closing:
            if value is not None:
                continue
            if stack:
                if stack[-1] == tag:
                    stack.pop()
                    if not stack and region_start is not None:
                        spans.append((region_start, match.end()))
                        region_start = None
            else:
                spans.append((match.start(), match.end()))
            continue

        if tag in {"function", "parameter"} and not value:
            continue
        if not stack:
            region_start = match.start()
        stack.append(tag)

    if stack and region_start is not None:
        spans.append((region_start, len(text)))
    if not spans:
        return text

    chunks: list[str] = []
    cursor = 0
    for start, end in spans:
        chunks.append(text[cursor:start])
        cursor = end
    chunks.append(text[cursor:])

    cleaned = chunks[0]
    for chunk in chunks[1:]:
        if cleaned and chunk:
            left_trimmed = cleaned.rstrip(" \t")
            right_trimmed = chunk.lstrip(" \t")
            if left_trimmed != cleaned or right_trimmed != chunk:
                needs_space = bool(
                    left_trimmed
                    and right_trimmed
                    and not left_trimmed[-1].isspace()
                    and not right_trimmed[0].isspace()
                )
                cleaned = left_trimmed + (" " if needs_space else "") + right_trimmed
                continue
            left, right = cleaned[-1], chunk[0]
            if left == "\n" and right == "\n":
                chunk = chunk[1:]
            elif not left.isspace() and not right.isspace():
                cleaned += " "
        cleaned += chunk
    return cleaned.strip()


def _agent_max_steps() -> int:
    return config.agent_max_steps()


# Track B: total tool calls allowed in one turn.
def _agent_max_tool_calls() -> int:
    return config.agent_max_tool_calls()


def _agent_tool_timeout() -> float:
    return config.agent_tool_timeout()


def _audit(user_id: str, action: str, details: dict[str, Any]) -> None:
    try:
        with get_db() as conn:
            audit(conn, user_id, action, details)
    except Exception as exc:  # observability must not break a turn
        logger.warning("could not write agent audit entry: %s", type(exc).__name__)


def _metric_token_count(usage: Any, key: str) -> int | None:
    value = usage.get(key) if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _record_llm_metrics(
    *,
    model: str,
    purpose: str,
    messages: list[dict[str, Any]],
    started_at: float,
    status: str,
    error: str | None = None,
    usage: Any = None,
    ttft_ms: int | None = None,
    completion: Any = None,
) -> None:
    try:
        from app.services.metrics import record_llm_call

        record_llm_call(
            model=model,
            purpose=purpose,
            prompt_tokens=_metric_token_count(usage, "prompt_tokens"),
            completion_tokens=_metric_token_count(usage, "completion_tokens"),
            ttft_ms=ttft_ms,
            total_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            status=status,
            error=error,
            prompt=messages,
            completion=completion,
        )
    except Exception as exc:  # metrics are best-effort and must not break a turn
        logger.warning("agent model metric dispatch failed (%s)", type(exc).__name__)


def _stream_response_events(
    response: httpx.Response, *, started_at: float | None = None
) -> Iterator[dict[str, Any]]:
    content_parts: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    pending_prefix = ""
    streaming_content = False
    started_at = started_at if started_at is not None else time.monotonic()
    ttft_ms: int | None = None
    usage: dict[str, Any] | None = None
    for line in response.iter_lines():
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            break
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(payload, dict):
            continue
        chunk_usage = payload.get("usage")
        if isinstance(chunk_usage, dict):
            usage = chunk_usage
        try:
            choice = (payload.get("choices") or [{}])[0]
        except (TypeError, IndexError):
            continue
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            continue
        if ttft_ms is None and (delta.get("content") or delta.get("tool_calls")):
            ttft_ms = max(0, int((time.monotonic() - started_at) * 1000))
        for fragment in delta.get("tool_calls") or []:
            if not isinstance(fragment, dict):
                continue
            index = fragment.get("index", 0)
            if not isinstance(index, int) or index < 0 or index > 64:
                continue
            current = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if isinstance(fragment.get("id"), str):
                current["id"] += fragment["id"]
            if fragment.get("type"):
                current["type"] = str(fragment["type"])
            function = fragment.get("function") or {}
            if isinstance(function.get("name"), str):
                current["function"]["name"] += function["name"]
            if isinstance(function.get("arguments"), str):
                current["function"]["arguments"] += function["arguments"]
        text = delta.get("content")
        if isinstance(text, str) and text:
            content_parts.append(text)
            if not calls:
                if streaming_content:
                    yield {"event": "delta", "text": text}
                else:
                    pending_prefix += text
                    if pending_prefix.strip():
                        streaming_content = True
                        yield {"event": "delta", "text": pending_prefix}
                        pending_prefix = ""
    yield {
        "event": "complete",
        "response": {
            "content": "".join(content_parts),
            "content_chunks": content_parts,
            "tool_calls": [calls[index] for index in sorted(calls)],
            "usage": usage,
            "ttft_ms": ttft_ms,
        },
    }


def _parse_stream_response(
    response: httpx.Response, *, started_at: float | None = None
) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for event in _stream_response_events(response, started_at=started_at):
        if event.get("event") == "complete":
            parsed = event["response"]
    return parsed


def _request_completion(
    client: httpx.Client,
    messages: list[dict[str, Any]],
    registry: ToolRegistry,
    *,
    stream: bool,
    allow_tools: bool = True,
    image_paths: list[Path] | None = None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    model = "unknown"
    route = None
    status = "error"
    error_type = None
    usage: Any = None
    ttft_ms: int | None = None
    completion: Any = None
    try:
        request = _model_request(messages, image_paths, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model") or "unknown")
        if allow_tools:
            body["tools"] = registry.openai_tools()
            body["tool_choice"] = "auto"
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)
        body["stream"] = stream
        if stream:
            with client.stream("POST", endpoint, headers=headers, json=body) as response:
                response.raise_for_status()
                parsed = _parse_stream_response(response, started_at=started_at)
            llm_fallback.record_result(route)
            usage = parsed.get("usage")
            ttft_ms = parsed.get("ttft_ms")
            completion = parsed.get("content") or parsed.get("tool_calls")
            status = "ok"
            return parsed
        response = client.post(endpoint, headers=headers, json=body)
        response.raise_for_status()
        llm_fallback.record_result(route)
        payload = response.json()
        usage = payload.get("usage") if isinstance(payload, dict) else None
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        completion = message.get("content") or message.get("tool_calls")
        status = "ok"
        return {
            "content": message.get("content") or "",
            "content_chunks": [],
            "tool_calls": message.get("tool_calls") or [],
            "usage": usage if isinstance(usage, dict) else None,
        }
    except Exception as exc:
        error_type = type(exc).__name__
        llm_fallback.record_result(route, error=exc)
        raise
    finally:
        _record_llm_metrics(
            model=model,
            purpose="agent",
            messages=messages,
            started_at=started_at,
            status=status,
            error=error_type,
            usage=usage,
            ttft_ms=ttft_ms,
            completion=completion,
        )


def _request_stream_completion(
    client: httpx.Client,
    messages: list[dict[str, Any]],
    registry: ToolRegistry,
    *,
    allow_tools: bool = True,
    image_paths: list[Path] | None = None,
) -> Iterator[dict[str, Any]]:
    started_at = time.monotonic()
    model = "unknown"
    route = None
    status = "error"
    error_type = None
    request_error: BaseException | None = None
    usage: Any = None
    ttft_ms: int | None = None
    completion: Any = None
    try:
        request = _model_request(messages, image_paths, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model") or "unknown")
        if allow_tools:
            body["tools"] = registry.openai_tools()
            body["tool_choice"] = "auto"
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)
        body["stream"] = True
        with client.stream("POST", endpoint, headers=headers, json=body) as response:
            response.raise_for_status()
            for event in _stream_response_events(response, started_at=started_at):
                if event.get("event") == "complete":
                    completed = event.get("response") or {}
                    usage = completed.get("usage")
                    ttft_ms = completed.get("ttft_ms")
                    completion = completed.get("content") or completed.get("tool_calls")
                yield event
        status = "ok"
    except Exception as exc:
        error_type = type(exc).__name__
        request_error = exc
        raise
    finally:
        outcome_error = request_error
        if status != "ok" and outcome_error is None:
            outcome_error = GeneratorExit()
        llm_fallback.record_result(route, error=outcome_error)
        _record_llm_metrics(
            model=model,
            purpose="agent",
            messages=messages,
            started_at=started_at,
            status=status,
            error=error_type,
            usage=usage,
            ttft_ms=ttft_ms,
            completion=completion,
        )


def _decode_text_tool_call(content: str, registry: ToolRegistry) -> list[dict[str, Any]]:
    """Recognize only a single, exact JSON envelope; never interpret arbitrary XML or prose."""
    text = content.strip()
    match = re.fullmatch(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", text, flags=re.IGNORECASE)
    if not match:
        match = re.fullmatch(r"<tool_call>\s*(\{[\s\S]*\})\s*</tool_call>", text)
    if not match:
        return []
    try:
        payload = json.loads(match.group(1))
    except (ValueError, TypeError):
        return []
    if not isinstance(payload, dict):
        return []
    function = payload.get("function") if isinstance(payload.get("function"), dict) else payload
    name = function.get("name") or function.get("tool")
    arguments = function.get("arguments", function.get("parameters", {}))
    if not isinstance(name, str) or name not in registry or not isinstance(arguments, (dict, str)):
        return []
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, TypeError):
            return []
    if not isinstance(arguments, dict):
        return []
    return [{"id": "text-" + secrets.token_hex(8), "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]


def _parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return {}, "도구 인자는 JSON 객체여야 합니다."
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}, "도구 인자를 JSON으로 읽을 수 없습니다."
    if not isinstance(parsed, dict):
        return {}, "도구 인자는 JSON 객체여야 합니다."
    return parsed, None


def _run_with_timeout(
    handler, ctx: ToolContext, args: dict[str, Any],
) -> tuple[ToolResult | None, str | None, int, bool]:
    started = time.monotonic()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-tool")
    future = executor.submit(handler, ctx, args)
    try:
        result = future.result(timeout=_agent_tool_timeout())
        if not isinstance(result, ToolResult):
            raise TypeError("도구가 ToolResult를 반환하지 않았습니다.")
        return result, None, int((time.monotonic() - started) * 1000), False
    except FutureTimeout:
        future.cancel()
        return None, "도구 실행 시간이 제한을 넘었습니다.", int((time.monotonic() - started) * 1000), True
    except Exception as exc:
        logger.warning("agent tool failed: %s", type(exc).__name__)
        return None, "도구 실행 중 오류가 발생했습니다.", int((time.monotonic() - started) * 1000), False
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _run_read_batch(
    plans: list[dict[str, Any]], max_workers: int,
) -> list[tuple[ToolResult | None, str | None, int, bool]]:
    """Run already validated read handlers concurrently and collect them in input order."""
    if not plans:
        return []
    executor = ThreadPoolExecutor(
        max_workers=min(max(1, max_workers), len(plans)),
        thread_name_prefix="agent-read",
    )
    futures = [
        executor.submit(_run_with_timeout, plan["tool"].run, plan["tool_ctx"], plan["validated_args"])
        for plan in plans
    ]
    outcomes: list[tuple[ToolResult | None, str | None, int, bool]] = []
    try:
        for future in futures:
            try:
                outcomes.append(future.result())
            except Exception as exc:  # isolate a worker failure from its peers
                logger.warning("parallel agent tool failed: %s", type(exc).__name__)
                outcomes.append((None, "도구 실행 중 오류가 발생했습니다.", 0, False))
        return outcomes
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _call_identifier(value: Any) -> str:
    if isinstance(value, str) and value and len(value) <= 128:
        return value
    return "call-" + secrets.token_hex(8)


def _completion_events(answer: str, *, stream: bool, content_chunks: list[str] | None = None) -> Iterator[dict[str, Any]]:
    chunks = [chunk for chunk in (content_chunks or []) if chunk] if stream else []
    if not chunks and answer:
        chunks = [answer]
    for chunk in chunks:
        yield {"event": "delta", "data": {"text": chunk}}


def run_agent_loop(
    messages: list[dict[str, Any]],
    ctx: ToolContext,
    *,
    stream: bool = False,
    image_paths: list[Path] | None = None,
    registry: ToolRegistry | None = None,
    transport: httpx.BaseTransport | None = None,
    steer_provider: Callable[[], list[str]] | None = None,
    stop_requested: Callable[[], bool] | None = None,
    on_llm_usage: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield tool/SSE-compatible events and finish with an internal ``complete`` event.

    ``steer_provider`` and ``stop_requested`` are optional hooks used by a
    delegated background segment: the provider returns user instructions that
    arrived mid-run (appended as a user turn before the next model round) and the
    stop predicate ends the loop between rounds. Ordinary chat turns pass neither.
    ``on_llm_usage`` receives each model response's usage object when the provider
    reports one, so a child run can count its own tokens without a second loop.
    """
    selected_registry = registry or build_registry(ctx.user_id)
    working = copy.deepcopy(messages)
    # Shared with every tool context of this turn; delegation reads cancellation and
    # its turn budget from here instead of starting its own loop bookkeeping.
    turn_state: dict[str, Any] = {}
    tool_events: list[dict[str, Any]] = []
    tool_records: list[dict[str, Any]] = []
    collected_sources: list[dict[str, Any]] = []
    seen_calls: set[str] = set()
    tool_steps = 0
    tool_call_count = 0
    tool_call_limit = _agent_max_tool_calls()
    tool_concurrency = config.agent_tool_concurrency()
    tool_cap_audited = False
    no_tool_instruction_added = False

    def add_no_tool_instruction() -> None:
        nonlocal no_tool_instruction_added
        if not no_tool_instruction_added:
            working.append({"role": "user", "content": NO_TOOL_INSTRUCTION})
            no_tool_instruction_added = True

    def audit_tool_cap() -> None:
        nonlocal tool_cap_audited
        if not tool_cap_audited and tool_call_count >= tool_call_limit:
            _audit(ctx.user_id, "agent.tool_cap_reached", {
                "conversation_id": ctx.conversation_id,
                "max_tool_calls": tool_call_limit,
                "executed_tool_calls": tool_call_count,
            })
            tool_cap_audited = True

    selected_transport = transport if transport is not None else MODEL_TRANSPORT

    try:
        client = httpx.Client(transport=selected_transport, timeout=config.model_timeout())
    except Exception as exc:
        logger.warning("agent model client unavailable: %s", type(exc).__name__)
        yield {"event": "fallback", "reason": "model_unavailable"}
        return

    try:
        with client:
            while True:
                if stop_requested is not None and stop_requested():
                    yield {"event": "canceled", "data": {"answer": ""}}
                    return
                if steer_provider is not None:
                    steer_messages = [
                        str(item).strip()
                        for item in (steer_provider() or [])
                        if str(item).strip()
                    ]
                    if steer_messages:
                        working.append({
                            "role": "user",
                            "content": "\n\n".join(
                                "[실행 중 추가 지시] " + item[:2000] for item in steer_messages
                            ),
                        })
                        yield {
                            "event": "steer",
                            "data": {
                                "count": len(steer_messages),
                                "messages": [item[:500] for item in steer_messages],
                            },
                        }
                allow_tools = tool_call_count < tool_call_limit
                if not allow_tools:
                    add_no_tool_instruction()
                round_emitted_delta = False
                try:
                    if stream:
                        response = {}
                        for stream_event in _request_stream_completion(
                            client,
                            working,
                            selected_registry,
                            allow_tools=allow_tools,
                            image_paths=image_paths if tool_steps == 0 else None,
                        ):
                            if stream_event.get("event") == "delta":
                                round_emitted_delta = True
                                yield {"event": "delta", "data": {"text": stream_event["text"]}}
                            elif stream_event.get("event") == "complete":
                                response = stream_event["response"]
                    else:
                        response = _request_completion(
                            client,
                            working,
                            selected_registry,
                            stream=False,
                            allow_tools=allow_tools,
                            image_paths=image_paths if tool_steps == 0 else None,
                        )
                except Exception as exc:
                    logger.warning("native tool calling failed: %s", type(exc).__name__)
                    if tool_steps == 0:
                        _audit(ctx.user_id, "agent.fallback", {"conversation_id": ctx.conversation_id, "reason": "provider_error"})
                        yield {"event": "fallback", "reason": "provider_error"}
                        return
                    answer = "도구 작업을 처리했지만 모델 응답이 중단되었습니다. 아래 도구 사용 내역을 확인해 주세요."
                    yield from _completion_events(answer, stream=stream)
                    yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                    return

                if on_llm_usage is not None:
                    usage = response.get("usage")
                    if isinstance(usage, dict):
                        try:
                            on_llm_usage(usage)
                        except Exception as exc:  # an observer must not break a turn
                            logger.warning("agent usage observer failed: %s", type(exc).__name__)

                calls = response.get("tool_calls")
                if not isinstance(calls, list):
                    calls = []
                if not calls and isinstance(response.get("content"), str):
                    calls = _decode_text_tool_call(response["content"], selected_registry)

                if not calls:
                    raw_answer_value = response.get("content")
                    raw_answer = raw_answer_value if isinstance(raw_answer_value, str) else ""
                    answer = strip_tool_call_markup(raw_answer)
                    if tool_steps == 0:
                        if answer.strip():
                            if not stream:
                                yield from _completion_events(answer, stream=False)
                            yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                            return
                        logger.warning("model returned no native tool calls; falling back to legacy chat path")
                        _audit(ctx.user_id, "agent.fallback", {"conversation_id": ctx.conversation_id, "reason": "no_tool_calls"})
                        yield {"event": "fallback", "reason": "no_tool_calls"}
                        return

                    if not answer.strip():
                        add_no_tool_instruction()
                        try:
                            retry_response = _request_completion(
                                client,
                                working,
                                selected_registry,
                                stream=False,
                                allow_tools=False,
                            )
                            retry_content = retry_response.get("content")
                            answer = strip_tool_call_markup(retry_content if isinstance(retry_content, str) else "")
                        except Exception as exc:
                            logger.warning("sanitized final-answer retry failed: %s", type(exc).__name__)
                            answer = ""
                        if not answer.strip():
                            answer = EMPTY_TOOL_ANSWER_FALLBACK

                    if stream:
                        if answer != raw_answer:
                            if round_emitted_delta:
                                yield {"event": "clear", "data": {"step": tool_steps, "reason": "sanitize"}}
                            yield from _completion_events(answer, stream=True)
                        elif not round_emitted_delta:
                            yield from _completion_events(answer, stream=True)
                    else:
                        yield from _completion_events(answer, stream=False)
                    yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                    return

                if round_emitted_delta and stream:
                    yield {"event": "clear", "data": {"step": tool_steps, "reason": "tool_round"}}

                if not allow_tools:
                    audit_tool_cap()
                    answer = f"턴당 도구 호출 한도({tool_call_limit}회)에 도달해 추가 도구 실행을 중단했습니다. 지금까지 확인한 결과를 바탕으로 답변해 주세요."
                    yield from _completion_events(answer, stream=stream)
                    yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                    return

                if tool_steps >= _agent_max_steps():
                    answer = f"도구 호출이 최대 반복 횟수({_agent_max_steps()}회)에 도달해 여기서 멈췄습니다. 필요한 내용을 더 구체적으로 나누어 요청해 주세요."
                    yield from _completion_events(answer, stream=stream)
                    yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                    return

                calls = calls[:MAX_TOOL_CALLS_PER_BATCH]
                normalized_calls: list[dict[str, Any]] = []
                for raw_call in calls:
                    raw_call = raw_call if isinstance(raw_call, dict) else {}
                    function = raw_call.get("function") if isinstance(raw_call.get("function"), dict) else {}
                    call_id = _call_identifier(raw_call.get("id"))
                    name = str(function.get("name") or "")[:100]
                    raw_args = function.get("arguments", {})
                    args, argument_error = _parse_arguments(raw_args)
                    normalized_calls.append({
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False) if argument_error is None else str(raw_args)[:2000],
                        },
                    })

                # Decide the whole round's executable prefix before dispatching any handler.
                remaining_tool_calls = max(0, tool_call_limit - tool_call_count)
                executable_call_count = min(len(normalized_calls), remaining_tool_calls)
                assistant_content = response.get("content") or None
                working.append({"role": "assistant", "content": assistant_content, "tool_calls": normalized_calls})

                # Validation and repetition detection are pure planning work. Handlers and
                # observable side effects still happen only when their plan is dispatched.
                plans: list[dict[str, Any]] = []
                planned_seen = set(seen_calls)
                for index, call in enumerate(normalized_calls):
                    function = call["function"]
                    call_id = call["id"]
                    name = function["name"]
                    if index >= executable_call_count:
                        plans.append({"index": index, "id": call_id, "name": name, "skipped": True})
                        continue

                    args, argument_error = _parse_arguments(function.get("arguments"))
                    try:
                        tool = selected_registry.get(name)
                        validated_args = tool.validate_args(args) if argument_error is None else {}
                        risk = tool.risk
                    except KeyError:
                        tool = None
                        validated_args = args
                        risk = "read"
                    except Exception:
                        tool = None
                        validated_args = args
                        risk = "read"
                        argument_error = argument_error or "도구 인자가 스키마와 일치하지 않습니다."

                    args_summary = summarize_tool_args(name, validated_args or args)
                    call_key = json.dumps([name, validated_args or args], sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
                    repeated = call_key in planned_seen
                    if not repeated:
                        planned_seen.add(call_key)
                    plans.append({
                        "index": index,
                        "id": call_id,
                        "name": name,
                        "args": args,
                        "argument_error": argument_error,
                        "tool": tool,
                        "validated_args": validated_args,
                        "risk": risk,
                        "args_summary": args_summary,
                        "repeated": repeated,
                        "trace_id": secrets.token_hex(16),
                        "step": tool_steps,
                    })
                seen_calls = planned_seen

                def start_tool_call(plan: dict[str, Any]) -> dict[str, Any]:
                    nonlocal tool_call_count
                    tool_call_count += 1
                    audit_tool_cap()
                    tool_ctx = copy.copy(ctx)
                    tool_ctx.tool_call_id = plan["id"]
                    tool_ctx.stop_requested = stop_requested
                    tool_ctx.turn_state = turn_state
                    tool_ctx.registry = selected_registry
                    plan["tool_ctx"] = tool_ctx
                    plan["started"] = time.monotonic()
                    display_name = plan["name"] or "unknown_tool"
                    base_event = {
                        "id": plan["id"],
                        "name": display_name,
                        "args_summary": plan["args_summary"],
                        "status": "running",
                        "step": plan["step"],
                        "index": plan["index"],
                    }
                    tool_events.append(dict(base_event))
                    _audit(ctx.user_id, "tool.invoked", {
                        "tool": display_name,
                        "call_id": plan["id"],
                        "conversation_id": ctx.conversation_id,
                        "step": plan["step"],
                        "index": plan["index"],
                    })
                    return {
                        "event": "tool_call",
                        "data": {
                            "id": plan["id"],
                            "name": display_name,
                            "args_summary": plan["args_summary"],
                            "step": plan["step"],
                            "index": plan["index"],
                        },
                    }

                def finish_tool_call(
                    plan: dict[str, Any], result: ToolResult, status: str, duration_ms: int,
                ) -> Iterator[dict[str, Any]]:
                    display_name = plan["name"] or "unknown_tool"
                    model_result_content = result.content
                    suspected_patterns: list[str] = []
                    if result.untrusted:
                        ctx.untrusted_seen = True
                        source_kind = source_kind_for_tool(plan["name"])
                        source = source_for_tool(plan["name"], result.content)
                        suspected_patterns = detect_injection("\n".join(text_leaves(result.content)))
                        if suspected_patterns:
                            _audit(ctx.user_id, "injection_suspected", {
                                "tool": display_name,
                                "call_id": plan["id"],
                                "patterns": suspected_patterns,
                                "source_kind": source_kind,
                            })
                        model_result_content = wrap_value(result.content, source)
                    if result.sources:
                        for source in result.sources:
                            enriched = dict(source)
                            if enriched.get("kind") == "web":
                                enriched["index"] = sum(1 for item in collected_sources if item.get("kind") == "web") + 1
                            collected_sources.append(enriched)
                    sanitized_args = plan["validated_args"] or plan["args"]
                    if plan["name"] == "search_documents" and isinstance(sanitized_args, dict) and sanitized_args.get("document_ids") is None:
                        sanitized_args = {**sanitized_args, "document_ids": []}
                    safe_args = sanitize_tool_args(plan["name"], sanitized_args)
                    record = {
                        "id": plan["trace_id"],
                        "call_id": plan["id"],
                        "tool": display_name,
                        "args_summary": plan["args_summary"][:300],
                        "args_json": json.dumps(safe_args, ensure_ascii=False, separators=(",", ":")),
                        "result_summary": result.summary[:500],
                        "status": status,
                        "ok": result.ok,
                        "duration_ms": duration_ms,
                        "approval_id": result.approval_id,
                        "created_at": None,
                    }
                    tool_records.append(record)

                    event_patch: dict[str, Any] = {
                        "id": plan["id"],
                        "name": display_name,
                        "step": plan["step"],
                        "index": plan["index"],
                        "ok": result.ok,
                        "summary": result.summary[:500],
                        "status": status,
                        "sources": collected_sources[-len(result.sources):] if result.sources else [],
                    }
                    if suspected_patterns:
                        event_patch["suspected_injection"] = True
                    if result.approval_id:
                        event_patch["approval"] = {
                            "approval_id": result.approval_id,
                            "kind": result.approval_kind,
                            "status": "pending",
                            "preview": result.approval_preview or {"label": "승인 요청", "requires_review": True},
                        }
                        yield {
                            "event": "approval_required",
                            "data": {
                                "tool_call_id": plan["id"],
                                "approval_id": result.approval_id,
                                "kind": result.approval_kind,
                                "preview": result.approval_preview or {"label": "승인 요청", "requires_review": True},
                                "step": plan["step"],
                                "index": plan["index"],
                            },
                        }
                    for existing in tool_events:
                        if existing["id"] == plan["id"]:
                            existing.update(event_patch)
                            break
                    record["event_json"] = json.dumps(
                        {key: event_patch[key] for key in ("id", "name", "args_summary", "ok", "summary", "status", "approval", "step", "index", "suspected_injection") if key in event_patch},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )

                    if status == "approval_pending":
                        action = "tool.approval_pending"
                    elif result.ok:
                        action = "tool.completed"
                    else:
                        action = "tool.failed"
                    _audit(ctx.user_id, action, {
                        "tool": display_name,
                        "call_id": plan["id"],
                        "status": status,
                        "duration_ms": duration_ms,
                        "step": plan["step"],
                        "index": plan["index"],
                    })
                    tool_payload = {"ok": result.ok, "result": model_result_content}
                    working.append({
                        "role": "tool",
                        "tool_call_id": plan["id"],
                        "name": display_name,
                        "content": json.dumps(tool_payload, ensure_ascii=False, default=str),
                    })
                    yield {
                        "event": "tool_result",
                        "data": event_patch,
                        "record": record,
                        "tool_event": next((item for item in tool_events if item["id"] == plan["id"]), dict(event_patch)),
                    }
                    if plan.get("repeated"):
                        answer = "같은 도구 요청이 반복되어 안전을 위해 작업을 중단했습니다. 질문을 더 구체적으로 나누어 주세요."
                        yield from _completion_events(answer, stream=stream)
                        yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
                        return True
                    return False

                def guard_denial(plan: dict[str, Any]) -> ToolResult | None:
                    """Refuse a call whose arguments contradict the user's instruction."""
                    verdict = param_guard.evaluate_call(
                        tool_name=plan["name"],
                        args=plan["validated_args"] or plan["args"],
                        instruction=ctx.instruction,
                    )
                    details = {
                        "tool": plan["name"] or "unknown_tool",
                        "call_id": plan["id"],
                        "conversation_id": ctx.conversation_id,
                        "codes": verdict.codes(),
                    }
                    if verdict.allowed:
                        if verdict.warnings:
                            _audit(ctx.user_id, "tool.param_guard_warning", details)
                        return None
                    _audit(ctx.user_id, "tool.param_guard_blocked", details)
                    return ToolResult(
                        ok=False,
                        content={
                            "error": verdict.reason,
                            "violations": [issue.code for issue in verdict.violations],
                        },
                        summary=verdict.reason,
                    )

                def execute_one(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
                    if plan["repeated"]:
                        result = ToolResult(ok=False, content={"error": "같은 도구와 인자가 반복되어 안전을 위해 중단했습니다."}, summary="같은 도구 요청이 반복되어 중단했습니다.")
                        status = "denied"
                        duration_ms = int((time.monotonic() - plan["started"]) * 1000)
                    elif plan["argument_error"]:
                        result = ToolResult(ok=False, content={"error": plan["argument_error"]}, summary="도구 인자가 올바르지 않습니다.")
                        status = "error"
                        duration_ms = int((time.monotonic() - plan["started"]) * 1000)
                    elif plan["tool"] is None:
                        result = ToolResult(ok=False, content={"error": "허용되지 않은 도구입니다."}, summary="허용되지 않은 도구 요청입니다.")
                        status = "error"
                        duration_ms = int((time.monotonic() - plan["started"]) * 1000)
                    elif plan["risk"] != "read":
                        denial = guard_denial(plan)
                        if denial is not None:
                            result = denial
                            status = "denied"
                            duration_ms = int((time.monotonic() - plan["started"]) * 1000)
                        elif plan["tool"].request_approval is None:
                            result = ToolResult(ok=False, content={"error": "승인 절차가 설정되지 않아 실행하지 않았습니다."}, summary="안전한 승인 절차가 없어 실행하지 않았습니다.")
                            status = "denied"
                            duration_ms = int((time.monotonic() - plan["started"]) * 1000)
                        else:
                            result, timeout_error, duration_ms, timed_out = _run_with_timeout(
                                plan["tool"].request_approval, plan["tool_ctx"], plan["validated_args"]
                            )
                            if timeout_error or result is None:
                                message = timeout_error or "도구 실행 중 오류가 발생했습니다."
                                result = ToolResult(ok=False, content={"error": message}, summary=message)
                                status = "timeout" if timed_out else "error"
                            elif result.approval_id:
                                status = "approval_pending"
                            elif result.ok:
                                status = "ok"
                            else:
                                status = "error"
                    else:
                        result, timeout_error, duration_ms, timed_out = _run_with_timeout(
                            plan["tool"].run, plan["tool_ctx"], plan["validated_args"]
                        )
                        if timeout_error or result is None:
                            message = timeout_error or "도구 실행 중 오류가 발생했습니다."
                            result = ToolResult(ok=False, content={"error": message}, summary=message)
                            status = "timeout" if timed_out else "error"
                        else:
                            status = "ok" if result.ok else "error"
                    return (yield from finish_tool_call(plan, result, status, duration_ms))

                def is_parallel_read(plan: dict[str, Any]) -> bool:
                    return (
                        not plan.get("skipped")
                        and not plan.get("argument_error")
                        and not plan.get("repeated")
                        and plan.get("tool") is not None
                        and plan.get("risk") == "read"
                        # Google token refresh performs a DB write; keep it as a read barrier.
                        and plan.get("name") != "calendar_list_events"
                    )

                position = 0
                while position < len(plans):
                    plan = plans[position]
                    if plan.get("skipped"):
                        audit_tool_cap()
                        summary = "턴당 도구 호출 한도에 도달해 이 도구는 실행하지 않았습니다."
                        display_name = plan["name"] or "unknown_tool"
                        event_patch = {
                            "id": plan["id"],
                            "name": display_name,
                            "step": tool_steps,
                            "index": plan["index"],
                            "ok": False,
                            "summary": summary,
                            "status": "skipped",
                            "sources": [],
                        }
                        tool_events.append(dict(event_patch))
                        record = {
                            "id": secrets.token_hex(16),
                            "call_id": plan["id"],
                            "tool": display_name,
                            "args_summary": "",
                            "args_json": "{}",
                            "result_summary": summary,
                            "status": "skipped",
                            "ok": False,
                            "duration_ms": 0,
                            "approval_id": None,
                            "created_at": None,
                            "event_json": json.dumps(event_patch, ensure_ascii=False, separators=(",", ":")),
                        }
                        tool_records.append(record)
                        working.append({
                            "role": "tool",
                            "tool_call_id": plan["id"],
                            "name": display_name,
                            "content": json.dumps({"ok": False, "error": summary}, ensure_ascii=False),
                        })
                        yield {"event": "tool_result", "data": event_patch, "record": record, "tool_event": dict(event_patch)}
                        position += 1
                        continue

                    if tool_concurrency > 1 and is_parallel_read(plan):
                        end = position
                        while end < len(plans) and is_parallel_read(plans[end]):
                            end += 1
                        batch = plans[position:end]
                        # Publish invocation events in model order before any batch results.
                        for batch_plan in batch:
                            yield start_tool_call(batch_plan)
                        outcomes = _run_read_batch(batch, tool_concurrency)
                        # Each worker has a private context snapshot; merge untrusted provenance
                        # only after the complete read batch and before the next barrier.
                        ctx.untrusted_seen = ctx.untrusted_seen or any(
                            result is not None and result.untrusted
                            for result, _error, _duration, _timed_out in outcomes
                        )
                        for batch_plan, (result, timeout_error, duration_ms, timed_out) in zip(batch, outcomes):
                            if timeout_error or result is None:
                                message = timeout_error or "도구 실행 중 오류가 발생했습니다."
                                result = ToolResult(ok=False, content={"error": message}, summary=message)
                                status = "timeout" if timed_out else "error"
                            else:
                                status = "ok" if result.ok else "error"
                            should_stop = yield from finish_tool_call(batch_plan, result, status, duration_ms)
                            if should_stop:
                                return
                        position = end
                        continue

                    yield start_tool_call(plan)
                    should_stop = yield from execute_one(plan)
                    if should_stop:
                        return
                    position += 1

                tool_steps += 1
    except GeneratorExit:
        raise
    except Exception as exc:
        logger.warning("agent loop stopped safely: %s", type(exc).__name__)
        if not tool_steps:
            _audit(ctx.user_id, "agent.fallback", {"conversation_id": ctx.conversation_id, "reason": "loop_error"})
            yield {"event": "fallback", "reason": "loop_error"}
            return
        answer = "도구 작업을 마쳤지만 결과를 정리하는 중 오류가 발생했습니다. 도구 사용 내역을 확인해 주세요."
        yield from _completion_events(answer, stream=stream)
        yield {"event": "complete", "data": {"answer": answer, "sources": collected_sources, "tool_events": tool_events, "tool_records": tool_records}}
