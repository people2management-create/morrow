from __future__ import annotations

from fastapi import APIRouter
from app.shared import *
from app.services.memory_index import index_memory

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
    start, end = normalize_datetime(payload.starts_at), normalize_datetime(payload.ends_at)
    if datetime.fromisoformat(end) <= datetime.fromisoformat(start):
        raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 뒤여야 합니다.")
    key = payload.idempotency_key or secrets.token_urlsafe(18)
    approval_id = secrets.token_hex(16)
    now = iso_now()
    body = {"title": payload.title.strip(), "starts_at": start, "ends_at": end, "notes": payload.notes.strip(), "provider": payload.provider, "destination": "Google Calendar 기본 캘린더" if payload.provider == "google-calendar" else "로컬 데모 캘린더", "reversible": True}
    with get_db() as conn:
        require_calendar(conn, user["id"], payload.provider)
        existing = conn.execute("SELECT * FROM approvals WHERE user_id=? AND idempotency_key=?", (user["id"], key)).fetchone()
        if existing:
            return {"id": existing["id"], "kind": existing["kind"], "status": existing["status"], "payload": json.loads(existing["payload_json"]), "result": json.loads(existing["result_json"])}
        conn.execute("INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)", (approval_id, user["id"], "calendar.create", json.dumps(body, ensure_ascii=False), "pending", key, now, now))
        audit(conn, user["id"], "approval.requested", {"approval_id": approval_id, "kind": "calendar.create"})
    return {"id": approval_id, "kind": "calendar.create", "status": "pending", "payload": body, "requires_explicit_approval": True}


@router.get("/api/approvals")
def list_approvals(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT id,kind,payload_json,status,result_json,created_at,updated_at FROM approvals WHERE user_id=? ORDER BY created_at DESC LIMIT 100", (user["id"],)).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload_json"]), "result": json.loads(row["result_json"])} for row in rows]


@router.post("/api/approvals/{approval_id}/approve")
def approve_action(approval_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    image_request: dict[str, Any] | None = None
    memory_to_index: str | None = None
    memory_response: dict[str, Any] | None = None
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM approvals WHERE id=? AND user_id=?", (approval_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="승인 요청을 찾을 수 없습니다.")
        if row["status"] == "approved":
            return {"id": approval_id, "status": "approved", "result": json.loads(row["result_json"]), "idempotent_replay": True}
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"이미 처리된 요청입니다: {row['status']}")
        if row["kind"] == "memory.propose":
            proposal = json.loads(row["payload_json"])
            content = str(proposal.get("content", "")).strip()
            if not content:
                raise HTTPException(status_code=400, detail="저장할 기억 내용이 없습니다.")
            memory_id = secrets.token_hex(16)
            now = iso_now()
            conn.execute("INSERT INTO memories(id,user_id,content,source,created_at,updated_at) VALUES(?,?,?,?,?,?)", (memory_id, user["id"], content, "AI 제안 (사용자 승인)", now, now))
            result = {"memory_id": memory_id, "message": "승인한 기억을 저장했습니다."}
            conn.execute("UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?", (json.dumps(result, ensure_ascii=False), now, approval_id))
            audit(conn, user["id"], "approval.executed", {"approval_id": approval_id, "kind": row["kind"], "memory_id": memory_id})
            memory_to_index = memory_id
            memory_response = {"id": approval_id, "status": "approved", "result": result, "idempotent_replay": False}
        elif row["kind"] == "image.generate":
            image_request = json.loads(row["payload_json"])
            # Reserve the one-shot approval before calling a billable provider. Concurrent
            # retries cannot submit a second image request while the first one is running.
            conn.execute("UPDATE approvals SET status='processing',result_json=?,updated_at=? WHERE id=?", (json.dumps({"message": "이미지 생성 처리 중"}, ensure_ascii=False), iso_now(), approval_id))
        elif row["kind"] == "calendar.create":
            event = json.loads(row["payload_json"])
            provider = event.get("provider", "demo-calendar")
            require_calendar(conn, user["id"], provider)
            if provider == "google-calendar":
                # Google event IDs are stable base32hex strings, so a retry after a network timeout
                # can safely query the same event instead of creating a duplicate.
                google_event_id = "c" + base64.b32hexencode(bytes.fromhex(approval_id)).decode().lower().rstrip("=")
                google_event = {"id": google_event_id, "summary": event["title"], "description": event["notes"], "start": {"dateTime": event["starts_at"]}, "end": {"dateTime": event["ends_at"]}}
                response = google_calendar_request(user["id"], "POST", "calendars/primary/events", body=google_event)
                if response.status_code == 409:
                    response = google_calendar_request(user["id"], "GET", f"calendars/primary/events/{google_event_id}")
                if response.status_code not in (200, 201):
                    raise HTTPException(status_code=502, detail="승인된 일정을 Google Calendar에 저장하지 못했습니다. 다시 시도하기 전에 캘린더에 중복 일정이 생겼는지 확인해 주세요.")
                saved = response.json()
                result = {"event_id": saved.get("id", google_event_id), "verified": True, "message": "Google Calendar에 일정이 생성됐습니다."}
            else:
                event_id = secrets.token_hex(16)
                conn.execute("INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) VALUES(?,?,?,?,?,?,?)", (event_id, user["id"], event["title"], event["starts_at"], event["ends_at"], event["notes"], iso_now()))
                result = {"event_id": event_id, "verified": True, "message": "로컬 데모 캘린더에 일정이 생성됐습니다."}
            conn.execute("UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?", (json.dumps(result, ensure_ascii=False), iso_now(), approval_id))
            audit(conn, user["id"], "approval.executed", {"approval_id": approval_id, "kind": row["kind"], "event_id": result["event_id"]})
            return {"id": approval_id, "status": "approved", "result": result, "idempotent_replay": False}
        else:
            raise HTTPException(status_code=400, detail="지원하지 않는 승인 작업입니다.")

    if memory_to_index:
        index_memory(memory_to_index, str(user["id"]))
        return memory_response or {"id": approval_id, "status": "approved", "result": {}, "idempotent_replay": False}
    if image_request is not None:
        from app.routers import system as system_routes

        try:
            generated = system_routes.generate_image(
                ImageInput(prompt=image_request["prompt"], size=image_request["size"], model=image_request["model"]),
                user,
            )
        except HTTPException as exc:
            result = {"message": "승인한 이미지 요청을 완료하지 못했습니다.", "detail": str(exc.detail)[:300]}
            with get_db() as conn:
                conn.execute("UPDATE approvals SET status='failed',result_json=?,updated_at=? WHERE id=? AND user_id=? AND status='processing'", (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]))
                audit(conn, user["id"], "approval.failed", {"approval_id": approval_id, "kind": "image.generate"})
            raise
        except Exception:
            result = {"message": "승인한 이미지 요청을 완료하지 못했습니다."}
            with get_db() as conn:
                conn.execute("UPDATE approvals SET status='failed',result_json=?,updated_at=? WHERE id=? AND user_id=? AND status='processing'", (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]))
                audit(conn, user["id"], "approval.failed", {"approval_id": approval_id, "kind": "image.generate"})
            raise HTTPException(status_code=502, detail=result["message"])
        result = {"image_id": generated["id"], "url": generated["url"], "message": "승인한 이미지가 생성됐습니다."}
        with get_db() as conn:
            conn.execute("UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=? AND user_id=? AND status='processing'", (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]))
            audit(conn, user["id"], "approval.executed", {"approval_id": approval_id, "kind": "image.generate", "image_id": generated["id"]})
        return {"id": approval_id, "status": "approved", "result": result, "idempotent_replay": False}
    raise HTTPException(status_code=400, detail="지원하지 않는 승인 작업입니다.")


@router.post("/api/approvals/{approval_id}/reject")
def reject_action(approval_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT status FROM approvals WHERE id=? AND user_id=?", (approval_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="승인 요청을 찾을 수 없습니다.")
        if row["status"] == "rejected":
            return {"id": approval_id, "status": "rejected", "idempotent_replay": True}
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"이미 처리된 요청입니다: {row['status']}")
        conn.execute("UPDATE approvals SET status='rejected',updated_at=? WHERE id=?", (iso_now(), approval_id))
        audit(conn, user["id"], "approval.rejected", {"approval_id": approval_id})
    return {"id": approval_id, "status": "rejected", "idempotent_replay": False}
