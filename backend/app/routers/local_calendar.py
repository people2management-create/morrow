"""Local calendar routes (D11): the user's own events plus the combined Google overlay.

Writes here follow the same CSRF rule as every other write route: the session cookie
must be accompanied by the ``X-CSRF-Token`` header (enforced in ``deps.CookieOrBearerAuth``).
Nothing in this module requires a demo- or Google-calendar connection.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.deps import current_user
from app.services import local_calendar

router = APIRouter()


class LocalEventCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    starts_at: str
    ends_at: str
    notes: str = Field(default="", max_length=2000)


class LocalEventUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    starts_at: str | None = None
    ends_at: str | None = None
    notes: str | None = Field(default=None, max_length=2000)


@router.get("/api/calendar/local/events")
def list_local_events(
    start: str,
    end: str,
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    """Events of the signed-in user that overlap the half-open window (max 90 days)."""
    return local_calendar.list_events(user["id"], start, end)


@router.post("/api/calendar/local/events")
def create_local_event(payload: LocalEventCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Create one local event without touching Google."""
    return local_calendar.create_event(user["id"], payload.title, payload.starts_at, payload.ends_at, payload.notes)


@router.patch("/api/calendar/local/events/{event_id}")
def update_local_event(
    event_id: str,
    payload: LocalEventUpdate,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Update the sent fields of one of the user's own events."""
    return local_calendar.update_event(
        user["id"],
        event_id,
        title=payload.title,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        notes=payload.notes,
    )


@router.delete("/api/calendar/local/events/{event_id}")
def delete_local_event(event_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Delete one of the user's own events."""
    local_calendar.delete_event(user["id"], event_id)
    return {"id": event_id, "deleted": True}


@router.get("/api/calendar/combined")
def combined_calendar(
    start: str,
    end: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Local events first, with Google overlaid read-only and its status reported."""
    return local_calendar.combined_view(user["id"], start, end)
