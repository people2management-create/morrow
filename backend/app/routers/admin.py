from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

from app import config
from app.shared import current_user, get_db, utc_now
from app.services.metrics import latency_summary

router = APIRouter()


def _admin(user: dict) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    return user


def _metric_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number < 0 or (isinstance(value, float) and not value.is_integer()):
        return None
    return number


@router.get("/api/admin/metrics")
def metrics(
    range: str | None = Query(default=None, pattern=r"^[0-9]{1,3}d$"),
    user: dict = Depends(current_user),
) -> dict:
    _admin(user)
    days = config.metrics_range_days() if range is None else min(365, max(1, int(range[:-1])))
    selected_range = f"{days}d"
    since = (utc_now() - timedelta(days=days)).isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT model,purpose,total_ms,ttft_ms,prompt_tokens,completion_tokens,status FROM llm_calls WHERE created_at>=? ORDER BY created_at",
            (since,),
        ).fetchall()
        tools = conn.execute(
            "SELECT tool,status,COUNT(*) AS count FROM tool_calls WHERE created_at>=? GROUP BY tool,status",
            (since,),
        ).fetchall()

    latencies = [row["total_ms"] for row in rows if row["total_ms"] is not None]
    ttft_values = [value for row in rows if (value := _metric_int(row["ttft_ms"])) is not None]
    token_counts = [
        (_metric_int(row["prompt_tokens"]), _metric_int(row["completion_tokens"]))
        for row in rows
    ]
    errors = sum(1 for row in rows if row["status"] not in {"ok", "success"})
    distributions: dict[str, int] = {}
    model_rows: dict[str, list] = {}
    provider_rows: dict[str, list] = {}
    for row in rows:
        model_rows.setdefault(str(row["model"]), []).append(row)
        key = f"{row['model']}:{row['purpose']}"
        distributions[key] = distributions.get(key, 0) + 1
        if row["purpose"].startswith("search_provider:"):
            provider = row["purpose"].split(":", 1)[1]
            provider_rows.setdefault(provider, []).append(row)

    provider_stats = {}
    for provider, provider_calls in provider_rows.items():
        provider_latencies = [row["total_ms"] for row in provider_calls if row["total_ms"] is not None]
        provider_errors = sum(1 for row in provider_calls if row["status"] not in {"ok", "success"})
        provider_stats[provider] = {
            "calls": len(provider_calls),
            "latency": latency_summary(provider_latencies),
            "error_rate": provider_errors / len(provider_calls) if provider_calls else 0.0,
        }

    model_stats: dict[str, dict] = {}
    for model_name, model_calls in sorted(model_rows.items()):
        model_token_counts = [
            (_metric_int(row["prompt_tokens"]), _metric_int(row["completion_tokens"]))
            for row in model_calls
        ]
        successes = sum(1 for row in model_calls if row["status"] in {"ok", "success"})
        model_stats[model_name] = {
            "calls": len(model_calls),
            "latency": latency_summary(
                row["total_ms"] for row in model_calls if row["total_ms"] is not None
            ),
            "token_usage": {
                "calls_with_usage": sum(
                    1 for prompt, completion in model_token_counts
                    if prompt is not None or completion is not None
                ),
                "prompt_tokens_total": sum(prompt or 0 for prompt, _completion in model_token_counts),
                "completion_tokens_total": sum(completion or 0 for _prompt, completion in model_token_counts),
            },
            "successes": successes,
            "success_rate": successes / len(model_calls) if model_calls else 0.0,
        }

    tool_stats: dict[str, dict] = {}
    for row in tools:
        stats = tool_stats.setdefault(row["tool"], {"calls": 0, "successes": 0, "statuses": {}})
        count = int(row["count"])
        stats["calls"] += count
        stats["statuses"][row["status"]] = count
        if row["status"] in {"ok", "success"}:
            stats["successes"] += count
    for stats in tool_stats.values():
        stats["success_rate"] = stats["successes"] / stats["calls"] if stats["calls"] else 0.0

    return {
        "range": selected_range,
        "calls": len(rows),
        "latency": latency_summary(latencies),
        "ttft": latency_summary(ttft_values),
        "token_usage": {
            "calls_with_usage": sum(1 for prompt, completion in token_counts if prompt is not None or completion is not None),
            "prompt_tokens_total": sum(prompt or 0 for prompt, _completion in token_counts),
            "completion_tokens_total": sum(completion or 0 for _prompt, completion in token_counts),
        },
        "error_rate": errors / len(rows) if rows else 0.0,
        "model_purpose": distributions,
        "models": model_stats,
        "search_providers": provider_stats,
        "tools": tool_stats,
    }
