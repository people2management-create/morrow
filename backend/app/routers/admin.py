from __future__ import annotations
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from app.shared import current_user, get_db, utc_now
from app.services.metrics import latency_summary
router = APIRouter()

def _admin(user: dict) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    return user

@router.get("/api/admin/metrics")
def metrics(range: str = Query(default="7d", pattern=r"^[0-9]{1,3}d$"), user: dict = Depends(current_user)) -> dict:
    _admin(user)
    days = min(365, max(1, int(range[:-1])))
    since = (utc_now() - timedelta(days=days)).isoformat()
    with get_db() as conn:
        rows = conn.execute("SELECT model,purpose,total_ms,status FROM llm_calls WHERE created_at>=? ORDER BY created_at", (since,)).fetchall()
        tools = conn.execute("SELECT tool,status,COUNT(*) AS count FROM tool_calls WHERE created_at>=? GROUP BY tool,status", (since,)).fetchall()
    latencies = [row["total_ms"] for row in rows if row["total_ms"] is not None]
    errors = sum(1 for row in rows if row["status"] not in {"ok", "success"})
    distributions: dict[str, int] = {}
    for row in rows:
        key = f"{row['model']}:{row['purpose']}"
        distributions[key] = distributions.get(key, 0) + 1
    tool_stats: dict[str, dict[str, int]] = {}
    for row in tools:
        tool_stats.setdefault(row["tool"], {})[row["status"]] = row["count"]
    return {"range": range, "calls": len(rows), "latency": latency_summary(latencies),
            "error_rate": (errors / len(rows)) if rows else 0.0,
            "model_purpose": distributions, "tools": tool_stats}
