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


class _CircuitBreaker:
    """Process-local breaker with one half-open probe and an injectable clock."""

    def __init__(self, clock: Callable[[], float] | None = None):
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_until: float | None = None
        self._probe_in_flight = False

    def allow_request(self) -> bool:
        with self._lock:
            if self._opened_until is None:
                return True
            now = self._clock()
            if now < self._opened_until or self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_until = None
            self._probe_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            if self._opened_until is not None:
                # A failed half-open probe starts a fresh cool-down window.
                self._opened_until = self._clock() + config.embeddings_breaker_seconds()
                self._probe_in_flight = False
                self._failures = config.embeddings_breaker_failures()
                return
            self._failures += 1
            if self._failures >= config.embeddings_breaker_failures():
                self._opened_until = self._clock() + config.embeddings_breaker_seconds()
                self._probe_in_flight = False


_breaker = _CircuitBreaker()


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
    try:
        response = httpx.post(
            endpoint,
            headers=headers,
            json={"model": config.embeddings_model(), "input": texts},
            timeout=timeout,
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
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
        return normalized
    except Exception as exc:
        _breaker.record_failure()
        logger.warning("embedding provider unavailable; using FTS5 only (%s)", type(exc).__name__)
        return None
