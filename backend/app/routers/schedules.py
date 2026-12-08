from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.services.scheduler import (
    ScheduleSpec,
    SchedulerService,
    create_schedule,
    delete_schedule,
    list_notifications,
    list_schedules,
    mark_notification_read,
    update_schedule,
)
from app.services.preflight import PreflightSpec
from app.shared import current_user

router = APIRouter()


class SchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    cron_expr: str | None = Field(default=None, min_length=1, max_length=100)
    run_at: str | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    enabled: bool | None = None
    preflight: PreflightSpec | None = None


class RunNowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=16, max_length=80, pattern=r"^[A-Za-z0-9._:-]+$")


@router.get("/api/schedules")
def get_schedules(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return list_schedules(str(user["id"]))


@router.post("/api/schedules")
def post_schedule(payload: ScheduleSpec, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        return create_schedule(str(user["id"]), payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/api/schedules/{schedule_id}")
def patch_schedule(
    schedule_id: str,
    payload: SchedulePatch,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="수정할 항목을 하나 이상 보내 주세요.")
    try:
        return update_schedule(str(user["id"]), schedule_id, changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/api/schedules/{schedule_id}")
def remove_schedule(schedule_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    delete_schedule(str(user["id"]), schedule_id)
    return {"status": "deleted"}


@router.post("/api/schedules/{schedule_id}/run-now")
def post_run_now(
    schedule_id: str,
    payload: RunNowRequest | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return SchedulerService().run_now(str(user["id"]), schedule_id, payload.request_id if payload else None)


@router.get("/api/notifications")
def get_notifications(
    limit: int = Query(default=50, ge=1, le=100),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    return list_notifications(str(user["id"]), limit)


@router.post("/api/notifications/{notification_id}/read")
def post_notification_read(
    notification_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return mark_notification_read(str(user["id"]), notification_id)
