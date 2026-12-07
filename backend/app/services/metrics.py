from __future__ import annotations
"""Best-effort LLM and tool metrics; never part of the request's failure path."""
import hashlib
import math
import os
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any
from app import config
from app.database import get_db


def _estimate_tokens(value: Any) -> int:
    if value is None:
        return 0
    return max(0, math.ceil(len(str(value)) / 4))


def prompt_fingerprint(prompt: Any) -> str | None:
    """Return only a digest when prompt logging is explicitly requested."""
    if not os.getenv("LOG_PROMPTS", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    return hashlib.sha256(str(prompt).encode("utf-8", "replace")).hexdigest()


def record_llm_call(*, user_id: str | None = None, conversation_id: str | None = None,
                    model: str = "unknown", purpose: str = "chat",
                    prompt_tokens: int | None = None, completion_tokens: int | None = None,
                    ttft_ms: int | None = None, total_ms: int | None = None,
                    status: str = "ok", error: str | None = None,
                    prompt: Any = None) -> None:
    """Persist aggregate call metadata. Every failure is intentionally swallowed."""
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO llm_calls(id,user_id,conversation_id,model,purpose,prompt_tokens,completion_tokens,ttft_ms,total_ms,status,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (os.urandom(16).hex(), user_id, conversation_id, model, purpose,
                 prompt_tokens if prompt_tokens is not None else _estimate_tokens(prompt),
                 completion_tokens, ttft_ms, total_ms, status,
                 (str(error)[:200] if error else None), datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
    except Exception:
        return


def percentile(values: Iterable[float], percentile_value: float) -> float | None:
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return None
    index = min(len(ordered) - 1, max(0, math.ceil((percentile_value / 100) * len(ordered)) - 1))
    return ordered[index]


def latency_summary(values: Iterable[float]) -> dict[str, float | None]:
    numbers = list(values)
    return {"p50_ms": percentile(numbers, 50), "p95_ms": percentile(numbers, 95)}
