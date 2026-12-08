"""HTTP surface for delegated background tasks (#3)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.services.background_tasks import (
    cancel_task,
    create_task,
    get_task,
    list_tasks,
    steer_task,
    task_events,
)
from app.shared import current_user

def _require_enabled() -> None:
    from app import config

    if not config.background_tasks_enabled():
        raise HTTPException(status_code=404, detail="백그라운드 작업 기능이 꺼져 있습니다.")


router = APIRouter(dependencies=[Depends(_require_enabled)])


class CreateTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=4000, description="백그라운드에서 수행할 작업")
    title: str | None = Field(default=None, max_length=100, description="작업 목록에 표시할 짧은 이름")
    conversation_id: str | None = Field(
        default=None, max_length=64, description="결과를 남길 기존 대화 ID"
    )


class SteerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000, description="실행 중 작업에 전달할 지시")


@router.get("/api/tasks")
def get_tasks(
    status: Literal["queued", "running", "waiting", "completed", "failed", "canceled"] | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    return list_tasks(str(user["id"]), status=status, limit=limit)


@router.post("/api/tasks")
def post_task(payload: CreateTaskInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return create_task(
        str(user["id"]),
        prompt=payload.prompt,
        title=payload.title,
        conversation_id=payload.conversation_id,
    )


@router.get("/api/tasks/{task_id}")
def get_task_detail(
    task_id: str,
    include_events: bool = Query(default=True),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    return get_task(str(user["id"]), task_id, include_events=include_events)


@router.get("/api/tasks/{task_id}/events")
def get_task_events(
    task_id: str,
    after_seq: int = Query(default=0, ge=0),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    return task_events(str(user["id"]), task_id, after_seq=after_seq)


@router.post("/api/tasks/{task_id}/steer")
def post_task_steer(
    task_id: str, payload: SteerInput, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return steer_task(str(user["id"]), task_id, payload.message)


@router.post("/api/tasks/{task_id}/cancel")
def post_task_cancel(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return cancel_task(str(user["id"]), task_id)
