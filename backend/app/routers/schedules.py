from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator

from app import config
from app.database import get_db
from app.shared import audit, current_user, iso_now
from app.services.scheduler import execute_schedule, next_occurrence

router = APIRouter()

class ScheduleInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    prompt: str = Field(min_length=1, max_length=12000)
    cron_expr: str | None = Field(default=None, max_length=120)
    run_at: str | None = Field(default=None, max_length=64)
    timezone: str = Field(default="Asia/Seoul", max_length=64)
    enabled: bool = True
    @model_validator(mode="after")
    def one_schedule_kind(self):
        if bool(self.cron_expr) == bool(self.run_at):
            raise ValueError("cron_expr 또는 run_at 중 하나만 입력해야 합니다.")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("지원하지 않는 시간대입니다.") from exc
        return self

class SchedulePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    prompt: str | None = Field(default=None, min_length=1, max_length=12000)
    cron_expr: str | None = Field(default=None, max_length=120)
    run_at: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None

def _row(row) -> dict[str, Any]:
    result = dict(row)
    result["enabled"] = bool(result["enabled"])
    return result

def _validate_schedule(payload: ScheduleInput | SchedulePatch) -> None:
    if payload.cron_expr and payload.run_at:
        raise HTTPException(status_code=422, detail="cron_expr 또는 run_at 중 하나만 입력해야 합니다.")
    if payload.cron_expr:
        from croniter import croniter
        if not croniter.is_valid(payload.cron_expr):
            raise HTTPException(status_code=422, detail="cron 표현식이 올바르지 않습니다.")
        probe = croniter(payload.cron_expr, datetime.now(ZoneInfo(payload.timezone or "Asia/Seoul")))
        first = probe.get_next(datetime)
        second = probe.get_next(datetime)
        if (second - first).total_seconds() < 15 * 60:
            raise HTTPException(status_code=422, detail="예약 작업의 최소 실행 간격은 15분입니다.")
    if payload.run_at:
        try:
            datetime.fromisoformat(payload.run_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="run_at은 ISO 8601 시각이어야 합니다.") from exc
    if payload.timezone:
        try:
            ZoneInfo(payload.timezone)
        except ZoneInfoNotFoundError as exc:
            raise HTTPException(status_code=422, detail="지원하지 않는 시간대입니다.") from exc

@router.get("/api/schedules")
def list_schedules(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM schedules WHERE user_id=? ORDER BY created_at DESC", (user["id"],)).fetchall()
    return [_row(row) for row in rows]

@router.post("/api/schedules", status_code=201)
def create_schedule(payload: ScheduleInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _validate_schedule(payload)
    with get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM schedules WHERE user_id=?", (user["id"],)).fetchone()[0]
        if count >= config.scheduler_max_per_user():
            raise HTTPException(status_code=429, detail="사용자당 예약 작업 한도에 도달했습니다.")
    now = datetime.now(timezone.utc)
    try:
        next_run = next_occurrence(payload.cron_expr, payload.run_at, payload.timezone, now)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_id = secrets.token_hex(16)
    now_text = iso_now()
    with get_db() as conn:
        conn.execute("INSERT INTO schedules(id,user_id,name,prompt,cron_expr,run_at,timezone,enabled,next_run_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (schedule_id, user["id"], payload.name.strip(), payload.prompt.strip(), payload.cron_expr, payload.run_at, payload.timezone, int(payload.enabled), next_run.isoformat(timespec="seconds") if next_run else None, now_text, now_text))
        audit(conn, user["id"], "scheduler.created", {"schedule_id": schedule_id})
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
    return _row(row)

@router.patch("/api/schedules/{schedule_id}")
def update_schedule(schedule_id: str, payload: SchedulePatch, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _validate_schedule(payload)
    changes = payload.model_dump(exclude_unset=True)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=? AND user_id=?", (schedule_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
        values = {**dict(row), **changes}
        if bool(values.get("cron_expr")) == bool(values.get("run_at")):
            raise HTTPException(status_code=422, detail="cron_expr 또는 run_at 중 하나만 입력해야 합니다.")
        try:
            next_run = next_occurrence(values.get("cron_expr"), values.get("run_at"), values.get("timezone") or "Asia/Seoul", datetime.now(timezone.utc))
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise HTTPException(status_code=422, detail="예약 시각 설정이 올바르지 않습니다.") from exc
        assignments = {key: values[key] for key in ("name", "prompt", "cron_expr", "run_at", "timezone", "enabled")}
        assignments["next_run_at"] = next_run.isoformat(timespec="seconds") if next_run else None
        assignments["updated_at"] = iso_now()
        conn.execute("UPDATE schedules SET name=:name,prompt=:prompt,cron_expr=:cron_expr,run_at=:run_at,timezone=:timezone,enabled=:enabled,next_run_at=:next_run_at,updated_at=:updated_at WHERE id=:id AND user_id=:user_id", {**assignments, "id": schedule_id, "user_id": user["id"]})
        audit(conn, user["id"], "scheduler.updated", {"schedule_id": schedule_id})
        result = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
    return _row(result)

@router.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        changed = conn.execute("DELETE FROM schedules WHERE id=? AND user_id=?", (schedule_id, user["id"])).rowcount
        if changed != 1:
            raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
        audit(conn, user["id"], "scheduler.deleted", {"schedule_id": schedule_id})
    return {"status": "deleted"}

@router.post("/api/schedules/{schedule_id}/run-now")
def run_now(schedule_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id=? AND user_id=?", (schedule_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
    with get_db() as conn:
        conn.execute("UPDATE schedules SET enabled=1 WHERE id=? AND user_id=?", (schedule_id, user["id"]))
        conn.execute("UPDATE schedules SET next_run_at=? WHERE id=? AND next_run_at IS NULL", (datetime.now(timezone.utc).isoformat(timespec="seconds"), schedule_id))
    return execute_schedule(schedule_id, now=datetime.now(timezone.utc), executor=None)

@router.get("/api/notifications")
def list_notifications(user: dict[str, Any] = Depends(current_user), unread_only: bool = Query(False)) -> list[dict[str, Any]]:
    with get_db() as conn:
        query = "SELECT * FROM notifications WHERE user_id=?" + (" AND read=0" if unread_only else "") + " ORDER BY created_at DESC LIMIT 100"
        return [dict(row) for row in conn.execute(query, (user["id"],)).fetchall()]

@router.post("/api/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        changed = conn.execute("UPDATE notifications SET read=1,read_at=? WHERE id=? AND user_id=?", (iso_now(), notification_id, user["id"])).rowcount
        if changed != 1:
            raise HTTPException(status_code=404, detail="알림을 찾을 수 없습니다.")
    return {"status": "read"}
