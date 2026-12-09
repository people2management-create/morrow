"""Morrow's own calendar: per-user CRUD over ``calendar_events`` and a combined view.

This is the data layer of the always-on 「일정」 tab (D11). Nothing here asks for a
demo- or Google-calendar connection: the local calendar belongs to the user, and Google
events are overlaid read-only when the account is connected. Google is called only when
connected, under a hard wall-clock ceiling, and any Google failure is reported as
``google_status: "error"`` while the local events are still returned (never a 502).
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from app.database import get_db
from app.services.google_oauth import google_calendar_request, google_config_missing
from app.shared import iso_now, normalize_datetime

logger = logging.getLogger("morrow.backend")

MAX_RANGE = timedelta(days=90)
GOOGLE_TIMEOUT_SECONDS = 5.0
GOOGLE_MAX_EVENTS = 250
MAX_EVENT_ROWS = 5_000
# The agent tool shows at most 50 own events per call; a full page is reported as truncated.
TOOL_EVENT_LIMIT = 50
SEOUL = timezone(timedelta(hours=9))

EVENT_COLUMNS = "id,title,starts_at,ends_at,notes,created_at"


def _range_bounds(start: str, end: str) -> tuple[datetime, datetime]:
    """Validate a requested window with the shared datetime rules (timezone required)."""
    start_utc = datetime.fromisoformat(normalize_datetime(start))
    end_utc = datetime.fromisoformat(normalize_datetime(end))
    if end_utc <= start_utc:
        raise HTTPException(status_code=422, detail="조회 종료 시각은 시작 시각보다 뒤여야 합니다.")
    if end_utc - start_utc > MAX_RANGE:
        raise HTTPException(status_code=422, detail="한 번에 최대 90일 범위까지 조회할 수 있습니다.")
    return start_utc, end_utc


def _event_times(starts_at: str, ends_at: str) -> tuple[str, str]:
    """Normalize both instants and require the end to be strictly after the start."""
    start = normalize_datetime(starts_at)
    end = normalize_datetime(ends_at)
    if datetime.fromisoformat(end) <= datetime.fromisoformat(start):
        raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 뒤여야 합니다.")
    return start, end


def _clean_title(title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="일정 이름을 입력해 주세요.")
    return cleaned


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "starts_at": str(row["starts_at"]),
        "ends_at": str(row["ends_at"]),
        "notes": str(row["notes"] or ""),
        "created_at": str(row["created_at"]),
    }


def _parsed_span(event: dict[str, Any]) -> tuple[datetime, datetime] | None:
    try:
        starts_at = datetime.fromisoformat(str(event["starts_at"]))
        ends_at = datetime.fromisoformat(str(event["ends_at"]))
    except (KeyError, TypeError, ValueError):
        return None
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    if ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    if ends_at <= starts_at:
        return None
    return starts_at, ends_at


def _overlaps(event: dict[str, Any], start_utc: datetime, end_utc: datetime) -> bool:
    span = _parsed_span(event)
    if span is None:
        return False
    starts_at, ends_at = span
    return starts_at < end_utc and ends_at > start_utc


def list_events(user_id: str, start: str, end: str) -> list[dict[str, Any]]:
    """Return the user's own events that overlap ``start``..``end`` (half-open)."""
    start_utc, end_utc = _range_bounds(start, end)
    # A one-day-widened SQL window keeps the (user_id, starts_at) index useful while the
    # exact check below stays correct for any stored offset; the final filter is Python.
    wide_start = (start_utc - timedelta(days=1)).isoformat(timespec="minutes")
    wide_end = (end_utc + timedelta(days=1)).isoformat(timespec="minutes")
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {EVENT_COLUMNS} FROM calendar_events "
            "WHERE user_id=? AND starts_at<? AND ends_at>? ORDER BY starts_at LIMIT ?",
            (user_id, wide_end, wide_start, MAX_EVENT_ROWS),
        ).fetchall()
    events = [_row_to_event(row) for row in rows]
    return [event for event in events if _overlaps(event, start_utc, end_utc)]


def list_events_for_tool(
    user_id: str, start: str, end: str, limit: int = TOOL_EVENT_LIMIT
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(events, truncated)`` for the agent tool (D12).

    The same window rules as :func:`list_events` apply. One extra row is fetched so a
    full page can be reported as truncated without a second query.
    """
    start_utc, end_utc = _range_bounds(start, end)
    wide_start = (start_utc - timedelta(days=1)).isoformat(timespec="minutes")
    wide_end = (end_utc + timedelta(days=1)).isoformat(timespec="minutes")
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {EVENT_COLUMNS} FROM calendar_events "
            "WHERE user_id=? AND starts_at<? AND ends_at>? ORDER BY starts_at LIMIT ?",
            (user_id, wide_end, wide_start, limit + 1),
        ).fetchall()
    events = [event for event in (_row_to_event(row) for row in rows) if _overlaps(event, start_utc, end_utc)]
    return events[:limit], len(events) > limit


def create_event(user_id: str, title: str, starts_at: str, ends_at: str, notes: str = "") -> dict[str, Any]:
    """Create one local event; no demo- or Google-calendar connection is required."""
    event_title = _clean_title(title)
    start, end = _event_times(starts_at, ends_at)
    event = {
        "id": secrets.token_hex(16),
        "title": event_title,
        "starts_at": start,
        "ends_at": end,
        "notes": (notes or "").strip(),
        "created_at": iso_now(),
    }
    with get_db() as conn:
        conn.execute(
            "INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event["id"], user_id, event["title"], event["starts_at"], event["ends_at"], event["notes"], event["created_at"]),
        )
    return event


def _owned_row(conn: sqlite3.Connection, user_id: str, event_id: str) -> sqlite3.Row:
    row = conn.execute(
        f"SELECT {EVENT_COLUMNS} FROM calendar_events WHERE id=? AND user_id=?",
        (event_id, user_id),
    ).fetchone()
    if not row:
        # Missing and someone else's event answer the same, so ids cannot be probed.
        raise HTTPException(status_code=404, detail="일정을 찾을 수 없습니다.")
    return row


def update_event(
    user_id: str,
    event_id: str,
    *,
    title: str | None = None,
    starts_at: str | None = None,
    ends_at: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Patch the fields that were sent; untouched fields keep their stored value."""
    if title is None and starts_at is None and ends_at is None and notes is None:
        raise HTTPException(status_code=422, detail="수정할 항목이 없습니다.")
    with get_db() as conn:
        row = _owned_row(conn, user_id, event_id)
        next_title = _clean_title(title) if title is not None else str(row["title"])
        start, end = _event_times(
            starts_at if starts_at is not None else str(row["starts_at"]),
            ends_at if ends_at is not None else str(row["ends_at"]),
        )
        next_notes = (notes or "").strip() if notes is not None else str(row["notes"] or "")
        conn.execute(
            "UPDATE calendar_events SET title=?,starts_at=?,ends_at=?,notes=? WHERE id=? AND user_id=?",
            (next_title, start, end, next_notes, event_id, user_id),
        )
    return {
        "id": str(event_id),
        "title": next_title,
        "starts_at": start,
        "ends_at": end,
        "notes": next_notes,
        "created_at": str(row["created_at"]),
    }


def delete_event(user_id: str, event_id: str) -> None:
    """Delete one of the user's own events; anything else is a 404."""
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM calendar_events WHERE id=? AND user_id=?", (event_id, user_id))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="일정을 찾을 수 없습니다.")


def _parse_google_time(container: Any) -> datetime | None:
    """Read a Google start/end object, treating a date-only value as that day in Seoul."""
    if not isinstance(container, dict):
        return None
    raw = container.get("dateTime") or container.get("date")
    if not raw:
        return None
    text = str(raw)
    if not container.get("dateTime"):
        try:
            day = datetime.fromisoformat(text).date()
        except ValueError:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=SEOUL)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SEOUL)
    return parsed


def _google_event(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    start = _parse_google_time(item.get("start"))
    end = _parse_google_time(item.get("end"))
    if start is None or end is None or end <= start:
        return None
    return {
        "id": str(item.get("id") or ""),
        "source": "google",
        "read_only": True,
        "title": str(item.get("summary") or "제목 없는 일정"),
        "starts_at": start.astimezone(timezone.utc).isoformat(timespec="minutes"),
        "ends_at": end.astimezone(timezone.utc).isoformat(timespec="minutes"),
        "notes": str(item.get("description") or ""),
    }


def _google_bound(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fetch_google_events(user_id: str, start_utc: datetime, end_utc: datetime) -> list[dict[str, Any]]:
    response = google_calendar_request(
        user_id,
        "GET",
        "calendars/primary/events",
        params={
            "timeMin": _google_bound(start_utc),
            "timeMax": _google_bound(end_utc),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": str(GOOGLE_MAX_EVENTS),
        },
    )
    response.raise_for_status()
    payload = response.json()
    items = payload.get("items") if isinstance(payload, dict) else None
    events = []
    for item in items or []:
        event = _google_event(item)
        if event is not None and _overlaps(event, start_utc, end_utc):
            events.append(event)
    return sorted(events, key=lambda event: (event["starts_at"], event["ends_at"], event["id"]))


def _google_events_with_deadline(user_id: str, start_utc: datetime, end_utc: datetime) -> list[dict[str, Any]]:
    """Run the Google fetch on a worker and stop waiting after the hard ceiling."""
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="morrow-google-calendar")
    future = executor.submit(_fetch_google_events, user_id, start_utc, end_utc)
    try:
        return future.result(timeout=GOOGLE_TIMEOUT_SECONDS)
    finally:
        # The caller must not wait for a stalled request; the worker ends on its own.
        executor.shutdown(wait=False)


def google_view(user_id: str, start_utc: datetime, end_utc: datetime) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(status, events)`` for the overlay, never raising for a Google problem."""
    with get_db() as conn:
        has_token = conn.execute("SELECT 1 FROM google_tokens WHERE user_id=?", (user_id,)).fetchone() is not None
    if not has_token or google_config_missing():
        return "disconnected", []
    try:
        return "connected", _google_events_with_deadline(user_id, start_utc, end_utc)
    except Exception as exc:  # noqa: BLE001 - Google must never block the local calendar
        logger.warning("Google Calendar overlay failed (%s); serving local events only", type(exc).__name__)
        return "error", []


def combined_view(user_id: str, start: str, end: str) -> dict[str, Any]:
    """Local events plus the read-only Google overlay and its connection status."""
    start_utc, end_utc = _range_bounds(start, end)
    local = [{"source": "local", **event} for event in list_events(user_id, start, end)]
    google_status, google = google_view(user_id, start_utc, end_utc)
    return {"local": local, "google": google, "google_status": google_status}
