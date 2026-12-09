from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.calendar_slots import (
    CalendarSlotsError,
    calendar_events_for_range,
    event_as_dict,
    find_conflicts,
    find_free_slots,
)
from app.tools.apptime import app_zone, as_app_timezone_iso
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CalendarRangeArgs(StrictInput):
    provider: Literal["auto", "google-calendar", "demo-calendar", "local"] = "auto"
    start_at: datetime = Field(description="조회 시작 시각(시간대 포함 ISO 8601)")
    end_at: datetime = Field(description="조회 종료 시각(시간대 포함 ISO 8601)")


class CalendarFindFreeSlotsArgs(CalendarRangeArgs):
    duration_minutes: int = Field(ge=1, le=1440, description="찾을 일정 길이(분)")


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    return schema


def _ok(content: Any, summary: str) -> ToolResult:
    return ToolResult(ok=True, content=content, summary=summary, untrusted=True)


def _error(message: str) -> ToolResult:
    return ToolResult(ok=False, content={"error": message}, summary=message)


def _run_find_free_slots(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    start_at = args["start_at"]
    end_at = args["end_at"]
    try:
        provider, events = calendar_events_for_range(
            ctx.user_id, start_at, end_at, str(args.get("provider", "auto"))
        )
        slots = find_free_slots(events, start_at, end_at, int(args["duration_minutes"]))
    except CalendarSlotsError as exc:
        return _error(str(exc))
    except HTTPException as exc:
        return _error(str(exc.detail))
    except httpx.HTTPError:
        return _error("캘린더 일정을 불러오지 못했습니다. 연결 상태를 확인해 주세요.")
    # D12b: slots are shown in APP_TIMEZONE, whatever timezone the request used.
    slot_rows = [
        {"starts_at": as_app_timezone_iso(start), "ends_at": as_app_timezone_iso(end)}
        for start, end in slots
    ]
    return _ok(
        {"provider": provider, "duration_minutes": int(args["duration_minutes"]), "slots": slot_rows},
        f"요청 범위에서 가능한 시간이 {len(slot_rows)}개 있습니다." if slot_rows else "요청 범위에서 가능한 시간을 찾지 못했습니다.",
    )


def _run_check_conflicts(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    start_at = args["start_at"]
    end_at = args["end_at"]
    try:
        provider, events = calendar_events_for_range(
            ctx.user_id, start_at, end_at, str(args.get("provider", "auto"))
        )
        conflicts = find_conflicts(events, start_at, end_at)
    except CalendarSlotsError as exc:
        return _error(str(exc))
    except HTTPException as exc:
        return _error(str(exc.detail))
    except httpx.HTTPError:
        return _error("캘린더 일정을 불러오지 못했습니다. 연결 상태를 확인해 주세요.")
    # D12b: conflicts are shown in APP_TIMEZONE, whatever timezone the request used.
    conflict_rows = [event_as_dict(event, app_zone()) for event in conflicts]
    return _ok(
        {"provider": provider, "has_conflict": bool(conflict_rows), "conflicts": conflict_rows},
        f"겹치는 일정 {len(conflict_rows)}개를 찾았습니다." if conflict_rows else "겹치는 일정이 없습니다.",
    )


def build_calendar_tools() -> tuple[Tool, Tool]:
    return (
        Tool(
            "calendar_find_free_slots",
            "morrow 자체 캘린더와 연결된 Google 캘린더를 읽어 일정 길이에 맞는 빈 시간 후보를 찾습니다. provider는 auto, google-calendar, demo-calendar, local 중 선택하며 auto는 연결된 캘린더를 쓰고, 아무것도 연결돼 있지 않으면 자체 캘린더를 읽습니다. 조회 범위 시작부터 30분 간격으로 최대 10개를 반환합니다. 일정은 조회만 하며 생성·수정하지 않습니다.",
            _schema(CalendarFindFreeSlotsArgs),
            "read",
            _run_find_free_slots,
            CalendarFindFreeSlotsArgs,
        ),
        Tool(
            "calendar_check_conflicts",
            "morrow 자체 캘린더와 연결된 Google 캘린더를 읽어 지정한 시작·종료 시각과 겹치는 일정을 확인합니다. provider는 auto, google-calendar, demo-calendar, local 중 선택합니다. 일정은 조회만 하며 생성·수정하지 않습니다.",
            _schema(CalendarRangeArgs),
            "read",
            _run_check_conflicts,
            CalendarRangeArgs,
        ),
    )


def register_calendar_tools(registry: ToolRegistry) -> None:
    for tool in build_calendar_tools():
        registry.register(tool)
