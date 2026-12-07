from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import Any, Callable, Literal

import httpx

from app import config

logger = logging.getLogger("morrow.rag.embeddings")
CircuitState = Literal["closed", "open", "half_open"]


class _CircuitBreaker:
    """Process-local breaker with one half-open probe and an injectable clock."""

    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_until: float | None = None
        self._probe_in_flight = False
        self._recovery_listeners: list[Callable[[], None]] = []
        self._open_listeners: list[Callable[[float], None]] = []

    def allow_request(self) -> bool:
        with self._lock:
            if self._opened_until is None:
                return True
            now = self._clock()
            if now < self._opened_until or self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def state(self) -> CircuitState:
        """Return the local breaker state without making a provider request."""
        with self._lock:
            if self._opened_until is None:
                return "closed"
            if self._clock() < self._opened_until:
                return "open"
            return "half_open"

    def add_recovery_listener(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if not any(listener == fn for listener in self._recovery_listeners):
                self._recovery_listeners.append(fn)

    def add_open_listener(self, fn: Callable[[float], None]) -> None:
        with self._lock:
            if not any(listener == fn for listener in self._open_listeners):
                self._open_listeners.append(fn)

    def record_success(self) -> None:
        with self._lock:
            recovered = self._opened_until is not None
            self._failures = 0
            self._opened_until = None
            self._probe_in_flight = False
            listeners = tuple(self._recovery_listeners) if recovered else ()
        # Listeners may schedule work; never run them while holding the breaker lock.
        for listener in listeners:
            try:
                listener()
            except Exception as exc:
                logger.warning("embedding recovery listener failed (%s)", type(exc).__name__)

    def record_failure(self) -> None:
        opened_until: float | None = None
        listeners: tuple[Callable[[float], None], ...] = ()
        with self._lock:
            if self._opened_until is not None:
                # A failed half-open probe starts a fresh cool-down window.
                self._opened_until = self._clock() + config.embeddings_breaker_seconds()
                self._probe_in_flight = False
                self._failures = config.embeddings_breaker_failures()
                opened_until = self._opened_until
                listeners = tuple(self._open_listeners)
            else:
                self._failures += 1
                if self._failures >= config.embeddings_breaker_failures():
                    self._opened_until = self._clock() + config.embeddings_breaker_seconds()
                    self._probe_in_flight = False
                    opened_until = self._opened_until
                    listeners = tuple(self._open_listeners)
        if opened_until is not None:
            for listener in listeners:
                try:
                    listener(opened_until)
                except Exception:
                    logger.warning("embedding open listener failed (%s)", type(listener).__name__)


_breaker = _CircuitBreaker()


def circuit_state() -> Literal["closed", "open", "half_open", "disabled"]:
    """Return breaker state without network I/O; unconfigured providers are disabled."""
    if not config.embeddings_api_base():
        return "disabled"
    return _breaker.state()


def add_recovery_listener(fn: Callable[[], None]) -> None:
    """Register a callback for each transition from open/half-open to closed."""
    _breaker.add_recovery_listener(fn)


def add_open_listener(fn: Callable[[float], None]) -> None:
    """Register a callback when the breaker opens; the argument is its deadline."""
    _breaker.add_open_listener(fn)


def embed_texts(
    texts: list[str], *, purpose: Literal["index", "query"] = "index"
) -> list[list[float]] | None:
    """Return embeddings, or None when the optional provider is unavailable."""
    if purpose not in {"index", "query"}:
        raise ValueError("purpose must be 'index' or 'query'")
    base = config.embeddings_api_base()
    if not base or not texts:
        return None
    if not _breaker.allow_request():
        logger.debug("embedding circuit is open; using FTS5 only")
        return None

    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = os.getenv("EMBEDDINGS_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    endpoint = base.rstrip("/") + "/embeddings"
    timeout_seconds = (
        config.embeddings_query_timeout() if purpose == "query"
        else config.embeddings_index_timeout()
    )
    timeout = httpx.Timeout(
        timeout_seconds,
        connect=min(1.0, timeout_seconds),
        read=timeout_seconds,
    )
    started_at = time.monotonic()
    status = "error"
    error_type = None
    usage: dict[str, Any] | None = None
    try:
        response = httpx.post(
            endpoint,
            headers=headers,
            json={"model": config.embeddings_model(), "input": texts},
            timeout=timeout,
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
        data = sorted(payload.get("data", []), key=lambda item: int(item.get("index", 0)))
        vectors = [item["embedding"] for item in data]
        expected_dim = config.embeddings_dim()
        if len(vectors) != len(texts):
            raise ValueError("embedding 응답 개수가 요청과 다릅니다")
        normalized: list[list[float]] = []
        for vector in vectors:
            values = [float(value) for value in vector]
            if len(values) != expected_dim or not all(math.isfinite(value) for value in values):
                raise ValueError("embedding 차원 또는 값이 올바르지 않습니다")
            normalized.append(values)
        _breaker.record_success()
        status = "ok"
        return normalized
    except Exception as exc:
        _breaker.record_failure()
        error_type = type(exc).__name__
        logger.warning("embedding provider unavailable; using FTS5 only (%s)", type(exc).__name__)
        return None
    finally:
        try:
            from app.services.metrics import record_llm_call

            prompt_tokens = usage.get("prompt_tokens") if usage else None
            record_llm_call(
                model=config.embeddings_model(),
                purpose=f"embed:{purpose}",
                prompt_tokens=prompt_tokens,
                total_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                status=status,
                error=error_type,
                prompt=texts,
            )
        except Exception as metrics_exc:  # metrics must never affect embedding fallback
            logger.warning("embedding metric dispatch failed (%s)", type(metrics_exc).__name__)
