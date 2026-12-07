"""Pure answer-verification contracts and offline stubs.

This module deliberately has no application imports, network access, or database
access.  Wave 5 will decide where (or whether) to wire it into the agent loop.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence, cast


VERDICTS = frozenset({"supported", "partial", "unsupported", "skipped"})


@dataclass(frozen=True)
class VerifyRequest:
    """The minimum context a verifier needs; evidence is untrusted by contract."""

    question: str
    answer: str
    evidence: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    attempt: int = 0

    def __post_init__(self) -> None:
        if self.attempt < 0:
            raise ValueError("attempt must be non-negative")
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "sources", tuple(self.sources))


@dataclass(frozen=True)
class VerifyResult:
    """Stable result shape for a future SSE ``verify`` event."""

    verdict: str
    score: float | None = None
    reason_codes: tuple[str, ...] = ()
    provider: str = "unknown"

    def __post_init__(self) -> None:
        verdict = self.verdict.strip().lower() if isinstance(self.verdict, str) else "skipped"
        object.__setattr__(self, "verdict", verdict if verdict in VERDICTS else "skipped")
        if self.score is not None:
            try:
                score = float(self.score)
            except (TypeError, ValueError):
                score = None
            object.__setattr__(self, "score", None if score is None else min(1.0, max(0.0, score)))
        object.__setattr__(
            self,
            "reason_codes",
            tuple(str(code).strip() for code in self.reason_codes if str(code).strip()),
        )
        object.__setattr__(self, "provider", str(self.provider or "unknown"))


class Verifier(Protocol):
    """Provider-neutral contract; implementations must not mutate the request."""

    def verify(self, request: VerifyRequest) -> VerifyResult:
        ...


VerifierCaller = Callable[[VerifyRequest], VerifyResult | Mapping[str, Any] | str]


def normalize_result(value: VerifyResult | Mapping[str, Any] | str | Any) -> VerifyResult:
    """Normalize provider output without allowing malformed output to fail open later."""
    if isinstance(value, VerifyResult):
        return value
    if isinstance(value, Mapping):
        return VerifyResult(
            verdict=str(value.get("verdict", "skipped")),
            score=value.get("score"),
            reason_codes=_as_reason_codes(value.get("reason_codes", ())),
            provider=str(value.get("provider", "unknown")),
        )
    if isinstance(value, str):
        return VerifyResult(verdict=value)
    return VerifyResult(verdict="skipped", reason_codes=("invalid_result",))


def _as_reason_codes(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        return tuple(str(item) for item in value)
    return ()


class _CallableVerifier:
    provider = "unknown"

    def __init__(self, caller: VerifierCaller):
        self._caller = caller

    def verify(self, request: VerifyRequest) -> VerifyResult:
        result = normalize_result(self._caller(request))
        if result.provider == "unknown":
            return VerifyResult(result.verdict, result.score, result.reason_codes, self.provider)
        return result


class SelfReflectionVerifier(_CallableVerifier):
    """Skeleton for asking the answer-generating model to reflect on its answer."""

    provider = "self"


class JudgeVerifier(_CallableVerifier):
    """Skeleton for a separate judge model using the same provider contract as J1."""

    provider = "judge"


class FakeVerifier:
    """Deterministic, offline verifier for tests and future integration tests."""

    def __init__(self, result: VerifyResult | Mapping[str, Any] | str = "skipped"):
        self._result = normalize_result(result)

    def verify(self, request: VerifyRequest) -> VerifyResult:
        del request
        return self._result


def verify_with_timeout(
    verifier: Verifier,
    request: VerifyRequest,
    timeout_seconds: float,
) -> VerifyResult:
    """Run a verifier with a bounded wait; all failures become a skipped result."""
    if timeout_seconds <= 0:
        return VerifyResult("skipped", reason_codes=("timeout",))
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="answer-verifier")
    try:
        future = pool.submit(verifier.verify, request)
        value = future.result(timeout=timeout_seconds)
        return normalize_result(value)
    except (FutureTimeoutError, TimeoutError):
        return VerifyResult("skipped", reason_codes=("timeout",))
    except Exception:
        return VerifyResult("skipped", reason_codes=("verifier_error",))
    finally:
        # A provider may not be cancellable, but the caller must not wait for it.
        pool.shutdown(wait=False, cancel_futures=True)
