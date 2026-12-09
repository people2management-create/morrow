from __future__ import annotations

import httpx
import json
import secrets
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app.database import get_db
from app.deps import current_user, require_calendar
from app.services.approvals import approve_approval, insert_approval, list_approvals as get_approvals, reject_approval
from app.services.google_oauth import google_calendar_request
from app.services.memory_index import index_memory
from app.shared import CalendarProposalInput, audit, iso_now, normalize_datetime, utc_now

router = APIRouter()

@router.get("/api/calendar/google-events")
def list_google_calendar_events(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    now = utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        response = google_calendar_request(user["id"], "GET", "calendars/primary/events", params={"timeMin": now, "singleEvents": "true", "orderBy": "startTime", "maxResults": 50})
        response.raise_for_status()
        items = response.json().get("items", [])
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Google Calendar 일정을 불러오지 못했습니다. 권한과 연결 상태를 확인해 주세요.")
    events = []
    for item in items:
        start = item.get("start", {}).get("dateTime") or item.get("start", {}).get("date")
        end = item.get("end", {}).get("dateTime") or item.get("end", {}).get("date")
        if not start or not end:
            continue
        events.append({"id": item.get("id", ""), "title": item.get("summary") or "제목 없는 일정", "starts_at": start, "ends_at": end, "notes": item.get("description", ""), "created_at": item.get("created") or iso_now()})
    return events


@router.get("/api/calendar/events")
def list_calendar_events(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        require_calendar(conn, user["id"])
        rows = conn.execute("SELECT id,title,starts_at,ends_at,notes,created_at FROM calendar_events WHERE user_id=? ORDER BY starts_at", (user["id"],)).fetchall()
    return [dict(row) for row in rows]


@router.post("/api/calendar/proposals")
def create_calendar_proposal(payload: CalendarProposalInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return _create_calendar_proposal(payload, user)


def _create_calendar_proposal(payload: CalendarProposalInput, user: dict[str, Any], approval_context: Any | None = None) -> dict[str, Any]:
    start, end = normalize_datetime(payload.starts_at), normalize_datetime(payload.ends_at)
    if datetime.fromisoformat(end) <= datetime.fromisoformat(start):
        raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 뒤여야 합니다.")
    key = payload.idempotency_key or secrets.token_urlsafe(18)
    approval_id = secrets.token_hex(16)
    now = iso_now()
    body = {"title": payload.title.strip(), "starts_at": start, "ends_at": end, "notes": payload.notes.strip(), "provider": payload.provider, "destination": "Google Calendar 기본 캘린더" if payload.provider == "google-calendar" else "morrow 자체 캘린더" if payload.provider == "local" else "로컬 데모 캘린더", "reversible": True}
    with get_db() as conn:
        require_calendar(conn, user["id"], payload.provider)
        existing = conn.execute("SELECT * FROM approvals WHERE user_id=? AND idempotency_key=?", (user["id"], key)).fetchone()
        if existing:
            return {"id": existing["id"], "kind": existing["kind"], "status": existing["status"], "payload": json.loads(existing["payload_json"]), "result": json.loads(existing["result_json"])}
        approval_id = insert_approval(
            conn,
            str(user["id"]),
            "calendar.create",
            body,
            idempotency_key=key,
            conversation_id=getattr(approval_context, "conversation_id", None),
            tool_call_id=getattr(approval_context, "tool_call_id", None),
            influenced_by_untrusted=bool(getattr(approval_context, "untrusted_seen", False)),
            source="agent_tool" if approval_context is not None else "calendar_api",
            instruction=getattr(approval_context, "instruction", None),
        )
    return {"id": approval_id, "kind": "calendar.create", "status": "pending", "payload": body, "requires_explicit_approval": True}


@router.get("/api/approvals")
def list_approvals(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return get_approvals(str(user["id"]))


@router.post("/api/approvals/{approval_id}/approve")
def approve_action(approval_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return approve_approval(approval_id, user, memory_indexer=index_memory)


@router.post("/api/approvals/{approval_id}/reject")
def reject_action(approval_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return reject_approval(approval_id, str(user["id"]))
