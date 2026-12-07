from __future__ import annotations

import hashlib
import json
import logging
import math
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from app import config
from app.database import get_db

logger = logging.getLogger("morrow.observability")

_reachability_lock = threading.Lock()
_reachability: dict[str, bool] = {"model": False, "search": False, "embeddings": False}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _optional_nonnegative_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _prompt_metadata(messages: Iterable[dict[str, Any]] | None) -> tuple[str | None, int | None]:
    """Hash only textual prompt parts; never persist prompt or image contents."""
    if messages is None:
        return None, None
    text_parts: list[str] = []
    try:
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
    except Exception:
        return None, None
    text = "\n".join(text_parts)
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), len(text)


def note_reachability(component: str, reachable: bool) -> None:
    if component not in _reachability:
        return
    with _reachability_lock:
        _reachability[component] = bool(reachable)


def reachability_snapshot() -> dict[str, bool]:
    with _reachability_lock:
        return dict(_reachability)


def _write_metric_row(
    *,
    model: str,
    purpose: str,
    total_ms: int,
    status: str,
    user_id: str | None = None,
    conversation_id: str | None = None,
    messages: Iterable[dict[str, Any]] | None = None,
    prompt_tokens: Any = None,
    completion_tokens: Any = None,
    ttft_ms: Any = None,
    error: str | None = None,
    created_at: str | None = None,
) -> None:
    if not config.observability_enabled():
        return
    try:
        prompt_hash, prompt_length = _prompt_metadata(messages)
        with get_db() as conn:
            conn.execute(
                "INSERT INTO llm_calls(id,user_id,conversation_id,model,purpose,prompt_tokens,completion_tokens,"
                "ttft_ms,total_ms,status,error,created_at,prompt_hash,prompt_length) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    secrets.token_hex(16),
                    user_id,
                    conversation_id,
                    str(model or "unknown")[:100],
                    str(purpose or "unknown")[:80],
                    _optional_nonnegative_int(prompt_tokens),
                    _optional_nonnegative_int(completion_tokens),
                    _optional_nonnegative_int(ttft_ms),
                    max(0, int(total_ms)),
                    status if status in {"ok", "error", "cancelled", "skipped"} else "error",
                    str(error or "")[:80] or None,
                    created_at or _iso_now(),
                    prompt_hash,
                    prompt_length,
                ),
            )
    except Exception as exc:  # Metrics are best-effort and must never interrupt product work.
        logger.warning("observability metric write failed (%s)", type(exc).__name__)


def record_llm_call(
    *,
    model: str,
    purpose: str,
    messages: Iterable[dict[str, Any]] | None,
    total_ms: int,
    status: str,
    user_id: str | None = None,
    conversation_id: str | None = None,
    prompt_tokens: Any = None,
    completion_tokens: Any = None,
    ttft_ms: Any = None,
    error: str | None = None,
) -> None:
    """Persist a privacy-minimal model-call record without propagating write failures."""
    if not purpose.startswith("embedding:") and not purpose.startswith("search_provider:"):
        note_reachability("model", status == "ok")
    _write_metric_row(
        model=model,
        purpose=purpose,
        messages=messages,
        total_ms=total_ms,
        status=status,
        user_id=user_id,
        conversation_id=conversation_id,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        ttft_ms=ttft_ms,
        error=error,
    )


def record_embedding_call(*, model: str, purpose: str, total_ms: int, status: str, error: str | None = None) -> None:
    note_reachability("embeddings", status == "ok")
    _write_metric_row(model=model, purpose=f"embedding:{purpose}", messages=None, total_ms=total_ms, status=status, error=error)


def record_search_provider(*, provider: str, total_ms: int, status: str, error: str | None = None) -> None:
    """Record only provider identity, duration and outcome; never query text or URL."""
    note_reachability("search", status == "ok")
    _write_metric_row(
        model="search",
        purpose=f"search_provider:{provider}",
        messages=None,
        total_ms=total_ms,
        status=status,
        error=error,
    )


def _percentile(values: list[int], percentile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


def _latency_summary(values: list[int]) -> dict[str, int | None]:
    return {
        "count": len(values),
        "p50_ms": _percentile(values, 0.50),
        "p95_ms": _percentile(values, 0.95),
    }


def admin_metrics(range_name: str, *, now: datetime | None = None) -> dict[str, Any]:
    if range_name not in {"1d", "7d", "30d"}:
        raise ValueError("range must be one of: 1d, 7d, 30d")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = (current.astimezone(timezone.utc) - timedelta(days=int(range_name[:-1]))).isoformat(timespec="seconds")
    with get_db() as conn:
        llm_rows = conn.execute(
            "SELECT model,purpose,total_ms,status,prompt_tokens,completion_tokens,ttft_ms "
            "FROM llm_calls WHERE created_at>=? ORDER BY created_at",
            (cutoff,),
        ).fetchall()
        tool_rows = conn.execute(
            "SELECT tool,status,duration_ms FROM tool_calls WHERE created_at>=? ORDER BY created_at",
            (cutoff,),
        ).fetchall()

    model_rows = [row for row in llm_rows if not str(row["purpose"]).startswith(("embedding:", "search_provider:"))]
    embedding_rows = [row for row in llm_rows if str(row["purpose"]).startswith("embedding:")]
    search_rows = [row for row in llm_rows if str(row["purpose"]).startswith("search_provider:")]

    def status_summary(rows: list[Any]) -> dict[str, Any]:
        errors = sum(row["status"] != "ok" for row in rows)
        return {
            "calls": len(rows),
            "errors": errors,
            "error_rate": errors / len(rows) if rows else 0.0,
            "latency_ms": _latency_summary([int(row["total_ms"]) for row in rows]),
        }

    purposes: dict[str, list[int]] = {}
    models: dict[str, int] = {}
    for row in model_rows:
        purpose = str(row["purpose"])
        purposes.setdefault(purpose, []).append(int(row["total_ms"]))
        model = str(row["model"])
        models[model] = models.get(model, 0) + 1

    embeddings: dict[str, list[Any]] = {}
    embedding_models: dict[str, int] = {}
    providers: dict[str, list[Any]] = {}
    for row in embedding_rows:
        purpose = str(row["purpose"]).partition(":")[2]
        embeddings.setdefault(purpose, []).append(row)
        model = str(row["model"])
        embedding_models[model] = embedding_models.get(model, 0) + 1
    for row in search_rows:
        provider = str(row["purpose"]).partition(":")[2]
        providers.setdefault(provider, []).append(row)

    tools: dict[str, dict[str, Any]] = {}
    for row in tool_rows:
        name = str(row["tool"])
        group = tools.setdefault(name, {"calls": 0, "successes": 0, "durations": []})
        group["calls"] += 1
        if row["status"] == "ok":
            group["successes"] += 1
        if row["duration_ms"] is not None:
            group["durations"].append(int(row["duration_ms"]))

    model_summary = status_summary(model_rows)
    model_summary.update({
        "purposes": {name: _latency_summary(values) for name, values in sorted(purposes.items())},
        "models": dict(sorted(models.items())),
        "tokens": {
            "prompt": sum(int(row["prompt_tokens"]) for row in model_rows if row["prompt_tokens"] is not None),
            "completion": sum(int(row["completion_tokens"]) for row in model_rows if row["completion_tokens"] is not None),
        },
        "ttft_ms": _latency_summary([int(row["ttft_ms"]) for row in model_rows if row["ttft_ms"] is not None]),
    })
    return {
        "range": range_name,
        "llm_calls": model_summary,
        "embeddings": {
            **status_summary(embedding_rows),
            "models": dict(sorted(embedding_models.items())),
            "purposes": {name: status_summary(rows) for name, rows in sorted(embeddings.items())},
        },
        "tool_calls": {
            name: {
                "calls": values["calls"],
                "successes": values["successes"],
                "success_rate": values["successes"] / values["calls"] if values["calls"] else 0.0,
                "latency_ms": _latency_summary(values["durations"]),
            }
            for name, values in sorted(tools.items())
        },
        "search_providers": {
            name: status_summary(rows) for name, rows in sorted(providers.items())
        },
    }
