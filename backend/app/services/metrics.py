from __future__ import annotations
"""Best-effort LLM and tool metrics; never part of the request's failure path."""
import hashlib
import logging
import math
import os
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any
from app import config
from app.database import get_db

logger = logging.getLogger("morrow.metrics")


def _estimate_tokens(value: Any) -> int:
    if value is None:
        return 0
    return max(0, math.ceil(len(str(value)) / 4))


def _nonnegative_int(value: Any) -> int | None:
    """Accept only finite, whole, nonnegative metric counts and durations."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def prompt_fingerprint(prompt: Any) -> str | None:
    """Return only a digest when prompt logging is explicitly requested."""
    if not config.log_prompts_enabled():
        return None
    return hashlib.sha256(str(prompt).encode("utf-8", "replace")).hexdigest()


def record_llm_call(*, user_id: str | None = None, conversation_id: str | None = None,
                    model: str = "unknown", purpose: str = "chat",
                    prompt_tokens: int | None = None, completion_tokens: int | None = None,
                    ttft_ms: int | None = None, total_ms: int | None = None,
                    status: str = "ok", error: str | None = None,
                    prompt: Any = None, completion: Any = None) -> None:
    """Persist aggregate call metadata. Every failure is intentionally swallowed."""
    try:
        estimated_fields: list[str] = []
        prompt_tokens = _nonnegative_int(prompt_tokens)
        completion_tokens = _nonnegative_int(completion_tokens)
        ttft_ms = _nonnegative_int(ttft_ms)
        total_ms = _nonnegative_int(total_ms)
        if prompt_tokens is None and prompt is not None:
            prompt_tokens = _estimate_tokens(prompt)
            estimated_fields.append("prompt_tokens")
        if completion_tokens is None and completion is not None:
            completion_tokens = _estimate_tokens(completion)
            estimated_fields.append("completion_tokens")
        if estimated_fields:
            logger.info(
                "LLM token counts estimated from text length",
                extra={"model": model, "purpose": purpose, "estimated_token_fields": estimated_fields},
            )
        if config.log_prompts_enabled() and prompt is not None:
            prompt_text = str(prompt)
            logger.info(
                "LLM prompt metadata",
                extra={"prompt_length": len(prompt_text), "prompt_sha256": prompt_fingerprint(prompt)},
            )
        with get_db() as conn:
            conn.execute(
                "INSERT INTO llm_calls(id,user_id,conversation_id,model,purpose,prompt_tokens,completion_tokens,ttft_ms,total_ms,status,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (os.urandom(16).hex(), user_id, conversation_id, model, purpose,
                 prompt_tokens, completion_tokens, ttft_ms, total_ms, status,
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
