from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable

import httpx

from app import config


@dataclass(frozen=True)
class RouteSelection:
    """A model endpoint selected for one chat request; credentials stay in memory only."""

    api_base: str
    model: str
    api_key: str | None
    is_fallback: bool
    generation: int
    failure_limit: int
    cooldown_seconds: float
    probe: bool = False
    tracked: bool = True


class _CircuitBreaker:
    """Thread-safe process-local breaker for the primary chat endpoint."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._opened_until: float | None = None
        self._probe_in_flight = False
        self._generation = 0

    def state(self) -> str:
        with self._lock:
            if self._opened_until is None:
                return "closed"
            if self._clock() < self._opened_until:
                return "open"
            return "half_open"

    def select(
        self,
        *,
        primary_base: str,
        primary_model: str,
        primary_api_key: str | None,
        fallback_base: str,
        fallback_model: str,
        fallback_api_key: str | None,
        failure_limit: int,
        cooldown_seconds: float,
        has_images: bool,
    ) -> RouteSelection:
        with self._lock:
            generation = self._generation
            now = self._clock()
            if self._opened_until is None:
                return RouteSelection(
                    primary_base,
                    primary_model,
                    primary_api_key,
                    False,
                    generation,
                    failure_limit,
                    cooldown_seconds,
                )

            if now < self._opened_until or self._probe_in_flight:
                if has_images:
                    # Image requests are never sent to a model whose vision support is unknown.
                    return RouteSelection(
                        primary_base,
                        primary_model,
                        primary_api_key,
                        False,
                        generation,
                        failure_limit,
                        cooldown_seconds,
                        tracked=False,
                    )
                return RouteSelection(
                    fallback_base,
                    fallback_model,
                    fallback_api_key,
                    True,
                    generation,
                    failure_limit,
                    cooldown_seconds,
                    tracked=False,
                )

            # The cooldown elapsed. Admit exactly one primary probe; concurrent
            # requests continue on the fallback until the probe completes.
            self._probe_in_flight = True
            return RouteSelection(
                primary_base,
                primary_model,
                primary_api_key,
                False,
                generation,
                failure_limit,
                cooldown_seconds,
                probe=True,
            )

    def record_result(self, route: RouteSelection, error: BaseException | None = None) -> None:
        if route.is_fallback or not route.tracked:
            return
        retryable = _is_retryable_failure(error) if error is not None else False
        with self._lock:
            if route.generation != self._generation:
                return

            if route.probe:
                if not self._probe_in_flight:
                    return
                self._probe_in_flight = False
                if error is None:
                    self._consecutive_failures = 0
                    self._opened_until = None
                    self._generation += 1
                elif retryable:
                    self._consecutive_failures = 0
                    self._opened_until = self._clock() + route.cooldown_seconds
                    self._generation += 1
                # A 4xx or non-network application error is neutral. A later
                # request may make another half-open probe.
                return

            if self._opened_until is not None:
                return
            if error is None:
                self._consecutive_failures = 0
                return
            if retryable:
                self._consecutive_failures += 1
                if self._consecutive_failures >= route.failure_limit:
                    self._consecutive_failures = 0
                    self._opened_until = self._clock() + route.cooldown_seconds
                    self._probe_in_flight = False
                    self._generation += 1


def _is_retryable_failure(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return 500 <= error.response.status_code < 600
    return isinstance(error, httpx.TransportError)


_breaker = _CircuitBreaker()


def select_route(
    *,
    primary_base: str,
    primary_model: str,
    primary_api_key: str | None,
    has_images: bool,
) -> RouteSelection | None:
    """Return a primary/fallback route only when both opt-in endpoint fields exist."""
    fallback_base = config.llm_fallback_api_base()
    fallback_model = config.llm_fallback_model()
    if not fallback_base or not fallback_model:
        return None
    return _breaker.select(
        primary_base=primary_base,
        primary_model=primary_model,
        primary_api_key=primary_api_key,
        fallback_base=fallback_base,
        fallback_model=fallback_model,
        fallback_api_key=config.llm_fallback_api_key(),
        failure_limit=config.llm_fallback_failures(),
        cooldown_seconds=config.llm_fallback_cooldown_seconds(),
        has_images=has_images,
    )


def record_result(route: RouteSelection | None, error: BaseException | None = None) -> None:
    """Best-effort breaker telemetry; it must never affect a chat response."""
    if route is None:
        return
    try:
        _breaker.record_result(route, error)
    except Exception:
        return


def circuit_state() -> str:
    """Return only the non-sensitive process-local circuit state."""
    return _breaker.state()
