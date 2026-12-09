from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import model_configured, model_timeout
from app.services import llm_fallback

logger = logging.getLogger("morrow.backend")


def call_model(
    messages: list[dict[str, Any]],
    image_paths: list[Path] | None = None,
    *,
    _configured=None,
    _request_builder=None,
    _timeout_getter=None,
    _logger=None,
) -> str | None:
    configured = _configured if _configured is not None else model_configured
    request_builder = _request_builder if _request_builder is not None else _model_request
    timeout_getter = _timeout_getter if _timeout_getter is not None else model_timeout
    log = _logger if _logger is not None else logger
    if not configured():
        return None
    endpoint = "(unknown)"
    model = os.getenv("OPENAI_MODEL", "unknown")
    route = None
    route_recorded = False
    started = time.monotonic()
    try:
        request = request_builder(messages, image_paths, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model", "unknown"))
        response = httpx.post(endpoint, headers=headers, json=body, timeout=timeout_getter())
        response.raise_for_status()
        llm_fallback.record_result(route)
        route_recorded = True
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        try:
            from app.services.metrics import record_llm_call

            record_llm_call(
                model=str(body.get("model", "unknown")),
                purpose="chat",
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                total_ms=int((time.monotonic() - started) * 1000),
                status="ok",
                prompt=messages,
                completion=content,
            )
        except Exception as metrics_exc:
            log.warning("model metric dispatch failed (%s)", type(metrics_exc).__name__)
        return content
    except Exception as exc:
        if not route_recorded:
            llm_fallback.record_result(route, error=exc)
        try:
            from app.services.metrics import record_llm_call
            record_llm_call(model=model, purpose="chat",
                            total_ms=int((time.monotonic() - started) * 1000), status="error", error=type(exc).__name__, prompt=messages)
        except Exception:
            pass
        log.warning("model call failed: %s", type(exc).__name__)
        return None


@dataclass(frozen=True)
class _FallbackModelRequest:
    endpoint: str
    headers: dict[str, str]
    body: dict[str, Any]
    route: llm_fallback.RouteSelection

    def __iter__(self):
        return iter((self.endpoint, self.headers, self.body))


def _model_request(
    messages: list[dict[str, Any]],
    image_paths: list[Path] | None = None,
    stream: bool = False,
    *,
    allow_fallback: bool = False,
) -> tuple[str, dict[str, str], dict[str, Any]] | _FallbackModelRequest:
    api_key = os.getenv("OPENAI_API_KEY")
    base = os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    prepared = list(messages)
    if image_paths:
        content: list[dict[str, Any]] = [{"type": "text", "text": prepared[-1]["content"]}]
        for image_path in image_paths[:4]:
            mime = mimetypes.guess_type(image_path.name)[0] or "image/jpeg"
            encoded = base64.b64encode(image_path.read_bytes()).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
        prepared[-1] = {**prepared[-1], "content": content}
    route = None
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    if allow_fallback:
        try:
            route = llm_fallback.select_route(
                primary_base=base,
                primary_model=model,
                primary_api_key=api_key,
                has_images=bool(image_paths),
            )
        except Exception:
            route = None
        if route is not None:
            base = route.api_base
            model = route.model
            api_key = route.api_key
    endpoint = base.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    body: dict[str, Any] = {"model": model, "messages": prepared, "temperature": 0.4}
    if stream:
        body["stream"] = True
    if route is not None:
        return _FallbackModelRequest(endpoint, headers, body, route)
    return endpoint, headers, body


def stream_model(
    messages: list[dict[str, Any]],
    image_paths: list[Path] | None = None,
    *,
    _configured=None,
    _request_builder=None,
    _timeout_getter=None,
    _logger=None,
):
    configured = _configured if _configured is not None else model_configured
    request_builder = _request_builder if _request_builder is not None else _model_request
    timeout_getter = _timeout_getter if _timeout_getter is not None else model_timeout
    log = _logger if _logger is not None else logger
    if not configured():
        raise RuntimeError("model is not configured")
    started = time.monotonic()
    endpoint = "(unknown)"
    model = os.getenv("OPENAI_MODEL", "unknown")
    route = None
    status = "error"
    error_type = None
    request_error: BaseException | None = None
    usage: dict[str, Any] | None = None
    ttft_ms: int | None = None
    completion_parts: list[str] = []
    try:
        request = request_builder(messages, image_paths, stream=True, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model") or "unknown")
        timeout = httpx.Timeout(connect=10.0, read=timeout_getter(), write=30.0, pool=10.0)
        with httpx.stream("POST", endpoint, headers=headers, json=body, timeout=timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    status = "ok"
                    return
                try:
                    payload = json.loads(data)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                chunk_usage = payload.get("usage")
                if isinstance(chunk_usage, dict):
                    usage = chunk_usage
                choices = payload.get("choices") or [{}]
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    continue
                delta_payload = choices[0].get("delta") or {}
                if not isinstance(delta_payload, dict):
                    continue
                delta = delta_payload.get("content")
                if delta:
                    if ttft_ms is None:
                        ttft_ms = max(0, int((time.monotonic() - started) * 1000))
                    completion_parts.append(delta)
                    yield delta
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
        try:
            from app.services.metrics import record_llm_call

            record_llm_call(
                model=model,
                purpose="chat",
                prompt_tokens=usage.get("prompt_tokens") if usage else None,
                completion_tokens=usage.get("completion_tokens") if usage else None,
                ttft_ms=ttft_ms,
                total_ms=max(0, int((time.monotonic() - started) * 1000)),
                status=status,
                error=error_type,
                prompt=messages,
                completion="".join(completion_parts),
            )
        except Exception as metrics_exc:  # streaming metrics must not break a response
            log.warning("stream model metric dispatch failed (%s)", type(metrics_exc).__name__)
