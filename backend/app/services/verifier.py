"""Unwired answer-verification contracts and fail-open test scaffolds.

This module deliberately has no network, database, prompt, or application-loop
integration. Provider callables are injected by a future, separately reviewed
integration.
"""

from __future__ import annotations

import inspect
import math
import queue
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, TypeAlias, cast

VerifyStatus: TypeAlias = Literal["supported", "partial", "unsupported", "skipped"]
_VALID_STATUSES = frozenset({"supported", "partial", "unsupported", "skipped"})
_REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_NOTE_CHARS = 500
_ACTIVE_CALLS = threading.BoundedSemaphore(value=1)


@dataclass(frozen=True, slots=True)
class VerifyEvidence:
    """A selected evidence excerpt; callers must treat its text as untrusted."""

    source_id: str
    kind: str
    text: str


@dataclass(frozen=True, slots=True)
class VerifyRequest:
    """Minimal input needed to compare an answer with selected evidence."""

    question: str
    answer: str
    evidence: tuple[VerifyEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """Normalized verdict; it is an annotation, never a replacement answer."""

    status: VerifyStatus
    score: float | None = None
    reason_code: str = "unspecified"
    note: str | None = None


class Verifier(Protocol):
    """Common synchronous contract for future verifier adapters."""

    def verify(self, request: VerifyRequest) -> VerifyResult:
        """Return a normalized verdict or a fail-open ``skipped`` result."""


VerifierCallable: TypeAlias = Callable[[VerifyRequest], object]


def _skipped(reason_code: str) -> VerifyResult:
    return VerifyResult(status="skipped", score=None, reason_code=reason_code)


def normalize_verify_result(value: object) -> VerifyResult:
    """Validate an adapter response and fail closed to a safe ``skipped`` value."""
    if isinstance(value, VerifyResult):
        raw: Mapping[str, object] = {
            "status": value.status,
            "score": value.score,
            "reason_code": value.reason_code,
            "note": value.note,
        }
    elif isinstance(value, Mapping):
        raw = cast(Mapping[str, object], value)
    else:
        return _skipped("invalid_result")

    raw_status = raw.get("status")
    if not isinstance(raw_status, str):
        return _skipped("invalid_status")
    status_text = raw_status.strip().lower()
    if status_text not in _VALID_STATUSES:
        return _skipped("invalid_status")
    status = cast(VerifyStatus, status_text)

    raw_score = raw.get("score")
    score: float | None = None
    if raw_score is not None:
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float, str)):
            return _skipped("invalid_score")
        try:
            score = float(raw_score)
        except (TypeError, ValueError, OverflowError):
            return _skipped("invalid_score")
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            return _skipped("invalid_score")

    raw_reason = raw.get("reason_code", "unspecified")
    if not isinstance(raw_reason, str) or not _REASON_CODE.fullmatch(raw_reason.strip()):
        reason_code = "invalid_reason_code"
    else:
        reason_code = raw_reason.strip()

    raw_note = raw.get("note")
    note = raw_note.strip()[:_MAX_NOTE_CHARS] or None if isinstance(raw_note, str) else None
    if status == "skipped":
        score = None
    return VerifyResult(status=status, score=score, reason_code=reason_code, note=note)


def run_with_timeout(
    caller: VerifierCallable,
    request: VerifyRequest,
    timeout_seconds: float,
) -> VerifyResult:
    """Invoke one synchronous callable with a hard return deadline and fail open.

    Python cannot stop a synchronous callable already running in a thread. The
    daemon worker therefore has a single process-wide slot that remains occupied
    until it exits; provider adapters must also enforce their own I/O deadline.
    """
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        return _skipped("invalid_timeout")
    timeout = float(timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        return _skipped("invalid_timeout")
    if not _ACTIVE_CALLS.acquire(blocking=False):
        return _skipped("busy")

    outcomes: queue.Queue[tuple[str, object | None]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            try:
                result = caller(request)
            except TimeoutError:
                outcomes.put(("timeout", None))
            except Exception:
                outcomes.put(("error", None))
            else:
                outcomes.put(("result", result))
        finally:
            _ACTIVE_CALLS.release()

    worker = threading.Thread(target=invoke, name="morrow-verifier", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _ACTIVE_CALLS.release()
        return _skipped("verifier_error")

    try:
        outcome, result = outcomes.get(timeout=timeout)
    except queue.Empty:
        return _skipped("timeout")
    if outcome == "timeout":
        return _skipped("timeout")
    if outcome == "error":
        return _skipped("verifier_error")
    if inspect.isawaitable(result):
        close = getattr(result, "close", None)
        if callable(close):
            close()
        return _skipped("async_not_supported")
    return normalize_verify_result(result)


class _InjectedVerifier:
    """Shared implementation for adapters whose provider is injected by a caller."""

    def __init__(self, caller: VerifierCallable | None = None, timeout_seconds: float = 3.0) -> None:
        self._caller = caller
        self._timeout_seconds = timeout_seconds

    def verify(self, request: VerifyRequest) -> VerifyResult:
        if self._caller is None:
            return _skipped("not_configured")
        return run_with_timeout(self._caller, request, self._timeout_seconds)


class SelfReflectionVerifier(_InjectedVerifier):
    """Scaffold for asking the generation model to review its own answer."""


class JudgeVerifier(_InjectedVerifier):
    """Scaffold for an independently benchmarked judgment-model adapter."""


class FakeVerifier:
    """Deterministic verifier for tests; no model or external service is called."""

    def __init__(self, result: VerifyResult | Mapping[str, object] | None = None) -> None:
        default = VerifyResult(status="supported", score=1.0, reason_code="fake_supported")
        self._result = normalize_verify_result(default if result is None else result)

    def verify(self, request: VerifyRequest) -> VerifyResult:
        del request
        return self._result
