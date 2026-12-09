from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import HTTPException

from app.database import get_db
from app.shared import google_calendar_request, require_calendar

UTC = timezone.utc
MAX_RANGE = timedelta(days=90)
SLOT_STEP = timedelta(minutes=30)
MAX_SLOTS = 10


class CalendarSlotsError(ValueError):
    """An expected, user-actionable calendar lookup error."""


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    starts_at: datetime
    ends_at: datetime


def _validated_range(start_at: datetime, end_at: datetime) -> tuple[datetime, datetime]:
    if start_at.tzinfo is None or start_at.utcoffset() is None:
        raise CalendarSlotsError("시작 시각에 시간대 정보가 필요합니다. 예: 2027-01-05T09:00:00+09:00")
    if end_at.tzinfo is None or end_at.utcoffset() is None:
        raise CalendarSlotsError("종료 시각에 시간대 정보가 필요합니다. 예: 2027-01-05T17:00:00+09:00")
    start_utc = start_at.astimezone(UTC)
    end_utc = end_at.astimezone(UTC)
    if end_utc <= start_utc:
        raise CalendarSlotsError("조회 종료 시각은 시작 시각보다 뒤여야 합니다.")
    if end_utc - start_utc > MAX_RANGE:
        raise CalendarSlotsError("한 번에 최대 90일 범위까지 조회할 수 있습니다.")
    return start_utc, end_utc


def _resolve_provider(user_id: str, requested: str) -> str:
    if requested not in {"auto", "google-calendar", "demo-calendar", "local"}:
        raise CalendarSlotsError("지원하지 않는 캘린더 제공자입니다.")
    with get_db() as conn:
        has_google = conn.execute(
            "SELECT 1 FROM google_tokens WHERE user_id=?", (user_id,)
        ).fetchone() is not None
        demo = conn.execute(
            "SELECT connected FROM integrations WHERE user_id=? AND provider='demo-calendar'",
            (user_id,),
        ).fetchone()
        has_demo = bool(demo and demo["connected"])
    provider = requested
    if provider == "auto":
        # D12: morrow's own calendar always exists, so there is no unconnected state.
        provider = "google-calendar" if has_google else "demo-calendar" if has_demo else "local"
    if provider == "local":
        return provider
    try:
        with get_db() as conn:
            require_calendar(conn, user_id, provider)
    except HTTPException as exc:
        raise CalendarSlotsError(str(exc.detail)) from exc
    return provider


def _parse_event_datetime(value: Any, fallback_tz: Any, zone_name: Any = None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        if len(value) == 10 and value[4:5] == "-":
            zone = fallback_tz
            if isinstance(zone_name, str) and zone_name:
                try:
                    zone = ZoneInfo(zone_name)
                except ZoneInfoNotFoundError:
                    zone = fallback_tz
            parsed_date = date.fromisoformat(value)
            parsed = datetime.combine(parsed_date, time.min, tzinfo=zone)
        else:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                parsed = parsed.replace(tzinfo=fallback_tz)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(UTC)


def _google_events(
    user_id: str, start_utc: datetime, end_utc: datetime, fallback_tz: Any
) -> list[CalendarEvent]:
    params: dict[str, Any] = {
        "timeMin": start_utc.isoformat().replace("+00:00", "Z"),
        "timeMax": end_utc.isoformat().replace("+00:00", "Z"),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": 2500,
    }
    try:
        response = google_calendar_request(
            user_id,
            "GET",
            "calendars/primary/events",
            params=params,
        )
        response.raise_for_status()
        payload = response.json()
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise CalendarSlotsError("캘린더 일정을 불러오지 못했습니다. 연결 상태를 확인해 주세요.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items", []), list):
        raise CalendarSlotsError("캘린더 응답을 확인하지 못했습니다. 다시 시도해 주세요.")

    events: list[CalendarEvent] = []
    for item in payload.get("items", []):
        if not isinstance(item, dict) or item.get("status") == "cancelled":
            continue
        if item.get("transparency") == "transparent":
            continue
        event_start = item.get("start") if isinstance(item.get("start"), dict) else {}
        event_end = item.get("end") if isinstance(item.get("end"), dict) else {}
        starts_at = _parse_event_datetime(
            event_start.get("dateTime") or event_start.get("date"),
            fallback_tz,
            event_start.get("timeZone"),
        )
        ends_at = _parse_event_datetime(
            event_end.get("dateTime") or event_end.get("date"),
            fallback_tz,
            event_end.get("timeZone"),
        )
        if starts_at is None or ends_at is None or ends_at <= starts_at:
            continue
        if starts_at < end_utc and ends_at > start_utc:
            events.append(
                CalendarEvent(
                    id=str(item.get("id") or ""),
                    title=str(item.get("summary") or "제목 없는 일정"),
                    starts_at=starts_at,
                    ends_at=ends_at,
                )
            )
    return sorted(events, key=lambda event: (event.starts_at, event.ends_at, event.id))


def _local_events(user_id: str, start_utc: datetime, end_utc: datetime) -> list[CalendarEvent]:
    """Read the user's own events (morrow's calendar; also the demo-calendar storage)."""
    start_value = start_utc.isoformat(timespec="minutes")
    end_value = end_utc.isoformat(timespec="minutes")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,title,starts_at,ends_at FROM calendar_events "
            "WHERE user_id=? AND starts_at<? AND ends_at>? ORDER BY starts_at LIMIT 2500",
            (user_id, end_value, start_value),
        ).fetchall()
    events: list[CalendarEvent] = []
    for row in rows:
        starts_at = _parse_event_datetime(row["starts_at"], UTC)
        ends_at = _parse_event_datetime(row["ends_at"], UTC)
        if starts_at is None or ends_at is None or ends_at <= starts_at:
            continue
        events.append(
            CalendarEvent(
                id=str(row["id"]),
                title=str(row["title"] or "제목 없는 일정"),
                starts_at=starts_at,
                ends_at=ends_at,
            )
        )
    return events


def calendar_events_for_range(
    user_id: str,
    start_at: datetime,
    end_at: datetime,
    provider: str = "auto",
) -> tuple[str, list[CalendarEvent]]:
    start_utc, end_utc = _validated_range(start_at, end_at)
    resolved_provider = _resolve_provider(user_id, provider)
    if resolved_provider == "google-calendar":
        events = _google_events(user_id, start_utc, end_utc, start_at.tzinfo)
    else:
        events = _local_events(user_id, start_utc, end_utc)
    return resolved_provider, events


def find_free_slots(
    events: list[CalendarEvent],
    start_at: datetime,
    end_at: datetime,
    duration_minutes: int,
) -> list[tuple[datetime, datetime]]:
    start_utc, end_utc = _validated_range(start_at, end_at)
    if duration_minutes < 1 or duration_minutes > 24 * 60:
        raise CalendarSlotsError("일정 길이는 1분에서 24시간 사이여야 합니다.")
    duration = timedelta(minutes=duration_minutes)
    slots: list[tuple[datetime, datetime]] = []
    cursor = start_utc
    while cursor + duration <= end_utc and len(slots) < MAX_SLOTS:
        slot_end = cursor + duration
        if not any(event.starts_at < slot_end and event.ends_at > cursor for event in events):
            slots.append((cursor.astimezone(start_at.tzinfo), slot_end.astimezone(start_at.tzinfo)))
        cursor += SLOT_STEP
    return slots


def find_conflicts(
    events: list[CalendarEvent], start_at: datetime, end_at: datetime
) -> list[CalendarEvent]:
    start_utc, end_utc = _validated_range(start_at, end_at)
    return [
        event
        for event in events
        if event.starts_at < end_utc and event.ends_at > start_utc
    ]


def event_as_dict(event: CalendarEvent, tz: Any) -> dict[str, str]:
    """Render one event in the given zone (the tool passes APP_TIMEZONE, D12b)."""
    return {
        "id": event.id,
        "title": event.title,
        "starts_at": event.starts_at.astimezone(tz).isoformat(timespec="seconds"),
        "ends_at": event.ends_at.astimezone(tz).isoformat(timespec="seconds"),
    }
