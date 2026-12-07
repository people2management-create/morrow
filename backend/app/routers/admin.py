from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from app.services.metrics import admin_metrics
from app.shared import current_user

router = APIRouter()


@router.get("/api/admin/metrics")
def get_admin_metrics(
    range: str = Query(default="7d", pattern="^(1d|7d|30d)$"),
    user: dict = Depends(current_user),
) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    return admin_metrics(range)
