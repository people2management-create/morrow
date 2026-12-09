from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import HTTPException

from app import config
from app.database import get_db, retry_locked
from app.services import param_guard, push_events
from app.shared import audit, iso_now

logger = logging.getLogger("morrow.approvals")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def approval_expiration(now: datetime | None = None) -> str | None:
    """Return the configured expiry time, or None when approvals do not expire."""
    config.approval_policy()
    ttl_minutes = config.approval_ttl_minutes()
    if ttl_minutes == 0:
        return None
    return _timestamp((now or _now()) + timedelta(minutes=ttl_minutes))


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_expired(expires_at: str | None, now: datetime) -> bool:
    if expires_at is None:
        return False
    try:
        return _parse_timestamp(expires_at) <= now.astimezone(timezone.utc)
    except (TypeError, ValueError):
        # A malformed deadline must not leave a pending approval valid indefinitely.
        return True


def _audit_outside_transaction(user_id: str, action: str, details: dict[str, Any]) -> None:
    """Persist an audit row even when the caller's transaction is rolled back later.

    A parameter-guard block raises HTTPException, so the caller's ``with get_db()`` block
    rolls back and every row written on that connection (including the blocked-attempt
    audit entry) disappears. Recording the refusal on its own connection and committing
    it immediately keeps the evidence that an action was attempted and refused.

    The caller may hold SQLite's single write lock, in which case this connection cannot
    commit until the caller finishes. It therefore waits only briefly and retries; if the
    row still cannot be stored, the refusal itself stands and the details go to the log.
    """

    def write() -> None:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=0.25, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            audit(conn, user_id, action, details)
            conn.commit()
        finally:
            conn.close()

    try:
        retry_locked(write, attempts=3, delay_seconds=0.05)
    except sqlite3.Error as exc:
        logger.error(
            "could not persist %s outside the caller transaction (%s): %s",
            action,
            type(exc).__name__,
            json.dumps(details, ensure_ascii=False),
        )


def insert_approval(
    conn: sqlite3.Connection,
    user_id: str,
    kind: str,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    conversation_id: str | None = None,
    tool_call_id: str | None = None,
    influenced_by_untrusted: bool = False,
    source: str = "agent_tool",
    instruction: str | None = None,
) -> str:
    """Insert an approval with policy metadata using the caller's transaction.

    When the caller passes the user's instruction for this turn, the parameter
    guard re-checks the stored payload against it before a pending request exists.
    """
    config.approval_policy()
    guard = param_guard.evaluate_approval(kind=kind, payload=payload, instruction=instruction)
    if not guard.allowed:
        _audit_outside_transaction(
            user_id,
            "approval.param_guard_blocked",
            {
                "kind": kind,
                "codes": guard.codes(),
                "tool_call_id": tool_call_id,
                "conversation_id": conversation_id,
                "source": source,
            },
        )
        raise HTTPException(status_code=400, detail=guard.reason)
    if guard.warnings:
        audit(
            conn,
            user_id,
            "approval.param_guard_warning",
            {
                "kind": kind,
                "codes": guard.codes(),
                "tool_call_id": tool_call_id,
                "conversation_id": conversation_id,
                "source": source,
            },
        )
    approval_id = secrets.token_hex(16)
    now = iso_now()
    key = idempotency_key or "agent-" + secrets.token_urlsafe(24)
    conn.execute(
        "INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at,"
        "tool_call_id,conversation_id,expires_at,influenced_by_untrusted) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id,
            user_id,
            kind,
            json.dumps(payload, ensure_ascii=False),
            "pending",
            key,
            now,
            now,
            tool_call_id,
            conversation_id,
            approval_expiration(),
            int(influenced_by_untrusted),
        ),
    )
    audit(
        conn,
        user_id,
        "approval.requested",
        {"approval_id": approval_id, "kind": kind, "source": source, "tool_call_id": tool_call_id},
    )
    push_events.notify_approval_pending(conn, user_id)
    return approval_id


@dataclass
class ApprovalExecution:
    response: dict[str, Any] | None = None
    memory_to_index: str | None = None
    image_request: dict[str, Any] | None = None
    tool_call_id: str | None = None


ApprovalHandler = Callable[[sqlite3.Connection, sqlite3.Row, dict[str, Any]], ApprovalExecution]


class ApprovalHandlerRegistry:
    """Explicit allowlist of approval kinds and their approval execution handlers."""

    def __init__(self) -> None:
        self._handlers: dict[str, ApprovalHandler] = {}

    def register(self, kind: str, handler: ApprovalHandler) -> None:
        if kind in self._handlers:
            raise ValueError(f"중복된 승인 종류입니다: {kind}")
        self._handlers[kind] = handler

    def get(self, kind: str) -> ApprovalHandler:
        handler = self._handlers.get(kind)
        if handler is None:
            raise HTTPException(status_code=400, detail="지원하지 않는 승인 작업입니다.")
        return handler

    def kinds(self) -> tuple[str, ...]:
        return tuple(self._handlers)


def _memory_proposal_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    proposal = json.loads(row["payload_json"])
    content = str(proposal.get("content", "")).strip()
    if not content:
        raise HTTPException(status_code=400, detail="저장할 기억 내용이 없습니다.")
    memory_id = secrets.token_hex(16)
    now = iso_now()
    conn.execute(
        "INSERT INTO memories(id,user_id,content,source,created_at,updated_at) VALUES(?,?,?,?,?,?)",
        (memory_id, user["id"], content, "AI 제안 (사용자 승인)", now, now),
    )
    result = {"memory_id": memory_id, "message": "승인한 기억을 저장했습니다."}
    conn.execute(
        "UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False), now, row["id"]),
    )
    audit(
        conn,
        user["id"],
        "approval.executed",
        {"approval_id": row["id"], "kind": row["kind"], "memory_id": memory_id, "tool_call_id": row["tool_call_id"]},
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False},
        memory_to_index=memory_id,
    )


def _image_generation_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    request = json.loads(row["payload_json"])
    # Reserve before invoking the provider; concurrent retries must not launch a second request.
    conn.execute(
        "UPDATE approvals SET status='processing',result_json=?,updated_at=? WHERE id=?",
        (json.dumps({"message": "이미지 생성 처리 중"}, ensure_ascii=False), iso_now(), row["id"]),
    )
    return ApprovalExecution(image_request=request, tool_call_id=row["tool_call_id"])


def _calendar_create_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    event = json.loads(row["payload_json"])
    provider = event.get("provider", "demo-calendar")
    # Kept as a lazy import so the router remains the injection seam used by tests.
    from app.routers import calendar as calendar_routes

    calendar_routes.require_calendar(conn, user["id"], provider)
    if provider == "google-calendar":
        # Google event IDs are stable base32hex strings, so a retry after an ambiguous result
        # can query the same event instead of creating a duplicate.
        google_event_id = "c" + base64.b32hexencode(bytes.fromhex(row["id"])).decode().lower().rstrip("=")
        google_event = {
            "id": google_event_id,
            "summary": event["title"],
            "description": event["notes"],
            "start": {"dateTime": event["starts_at"]},
            "end": {"dateTime": event["ends_at"]},
        }
        response = calendar_routes.google_calendar_request(
            user["id"], "POST", "calendars/primary/events", body=google_event
        )
        if response.status_code == 409:
            response = calendar_routes.google_calendar_request(
                user["id"], "GET", f"calendars/primary/events/{google_event_id}"
            )
        if response.status_code not in (200, 201):
            raise HTTPException(
                status_code=502,
                detail="승인된 일정을 Google Calendar에 저장하지 못했습니다. 다시 시도하기 전에 캘린더에 중복 일정이 생겼는지 확인해 주세요.",
            )
        saved = response.json()
        result = {
            "event_id": saved.get("id", google_event_id),
            "verified": True,
            "message": "Google Calendar에 일정이 생성됐습니다.",
        }
    else:
        event_id = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) VALUES(?,?,?,?,?,?,?)",
            (event_id, user["id"], event["title"], event["starts_at"], event["ends_at"], event["notes"], iso_now()),
        )
        result = {
            "event_id": event_id,
            "verified": True,
            "message": "morrow 자체 캘린더에 일정이 생성됐습니다."
            if provider == "local"
            else "로컬 데모 캘린더에 일정이 생성됐습니다.",
        }
    conn.execute(
        "UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False), iso_now(), row["id"]),
    )
    audit(
        conn,
        user["id"],
        "approval.executed",
        {"approval_id": row["id"], "kind": row["kind"], "event_id": result["event_id"], "tool_call_id": row["tool_call_id"]},
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False},
    )


def _code_run_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = json.loads(row["payload_json"])
    language = str(payload.get("language", ""))
    code = payload.get("code")
    if not config.sandbox_enabled():
        raise HTTPException(status_code=409, detail="코드 실행 샌드박스가 꺼져 있습니다. 새 승인 요청을 만들 수 없습니다.")
    if language not in {"python", "javascript"} or not isinstance(code, str):
        raise HTTPException(status_code=400, detail="코드 실행 승인 요청의 형식이 올바르지 않습니다.")
    if payload.get("code_sha256") != hashlib.sha256(code.encode("utf-8")).hexdigest():
        raise HTTPException(status_code=409, detail="승인 요청의 코드 해시가 일치하지 않습니다. 새 요청을 만들어 주세요.")
    if (
        payload.get("network") != config.sandbox_network()
        or payload.get("memory") != config.sandbox_memory()
        or payload.get("cpus") != config.sandbox_cpus()
        or payload.get("pids_limit") != config.sandbox_pids_limit()
        or payload.get("output_bytes") != config.sandbox_output_bytes()
        or payload.get("image") != config.sandbox_image(language)
    ):
        raise HTTPException(status_code=409, detail="샌드박스 설정이 승인 요청 후 변경됐습니다. 새 코드 실행 요청을 만들어 주세요.")

    approval_id = str(row["id"])
    user_id = str(user["id"])
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status='processing',result_json=?,updated_at=? "
        "WHERE id=? AND user_id=? AND status='pending'",
        (json.dumps({"message": "승인된 코드를 샌드박스에서 실행 중입니다."}, ensure_ascii=False), now, approval_id, user_id),
    )
    if conn.execute("SELECT changes()").fetchone()[0] != 1:
        raise HTTPException(status_code=409, detail="이 승인 요청은 이미 처리 중이거나 처리됐습니다.")
    conn.commit()

    try:
        from app.services.sandbox_runner import SandboxError, run_code

        output = run_code(
            language=language,
            code=code,
            files=payload.get("files", []),
            timeout_s=payload.get("timeout_s"),
        )
        result = {
            "message": "코드 실행이 완료됐습니다." if output.exit_code == 0 and not output.timed_out else "코드 실행 결과를 확인해 주세요.",
            "language": language,
            "stdout": output.stdout,
            "stderr": output.stderr,
            "exit_code": output.exit_code,
            "duration_ms": output.duration_ms,
            "timed_out": output.timed_out,
            "truncated": output.truncated,
        }
        status = "approved"
        audit_action = "approval.executed"
    except Exception as exc:
        from app.services.sandbox_runner import SandboxError

        message = str(exc) if isinstance(exc, SandboxError) else "샌드박스 실행에 실패했습니다. 운영자가 실행 환경을 확인해야 합니다."
        result = {"message": message, "language": language, "error": True}
        status = "failed"
        audit_action = "approval.failed"

    finished_at = iso_now()
    conn.execute(
        "UPDATE approvals SET status=?,result_json=?,updated_at=? WHERE id=? AND user_id=? AND status='processing'",
        (status, json.dumps(result, ensure_ascii=False), finished_at, approval_id, user_id),
    )
    audit(
        conn,
        user_id,
        audit_action,
        {
            "approval_id": approval_id,
            "kind": "code.run",
            "tool_call_id": row["tool_call_id"],
            "language": language,
            "exit_code": result.get("exit_code"),
            "duration_ms": result.get("duration_ms"),
            "timed_out": result.get("timed_out", False),
            "truncated": result.get("truncated", False),
        },
    )
    return ApprovalExecution(
        response={"id": approval_id, "status": status, "result": result, "idempotent_replay": False},
    )

def _mcp_call_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = json.loads(row["payload_json"])
    from app.services import mcp_manager
    server = mcp_manager.get_server(str(user["id"]), str(payload.get("server_id", "")))
    result = mcp_manager.call(server, str(payload.get("tool", "")), dict(payload.get("arguments") or {}))
    response = {"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False}
    conn.execute("UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?", (json.dumps(response, ensure_ascii=False), iso_now(), row["id"]))
    audit(conn, user["id"], "approval.executed", {"approval_id": row["id"], "kind": row["kind"], "tool_call_id": row["tool_call_id"]})
    return ApprovalExecution(response=response)


def _schedule_create_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    from app.services.scheduler import insert_schedule

    payload = json.loads(row["payload_json"])
    payload.pop("title", None)  # Presentation-only summary used by the existing approval card.
    schedule = insert_schedule(conn, str(user["id"]), payload)
    result = {"schedule_id": schedule["id"], "message": "승인한 예약 작업을 저장했습니다."}
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False), now, row["id"]),
    )
    audit(
        conn,
        str(user["id"]),
        "approval.executed",
        {"approval_id": row["id"], "kind": row["kind"], "schedule_id": schedule["id"], "tool_call_id": row["tool_call_id"]},
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False},
    )

def _topic_memory_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    """Merge one approved fact into a topic (#5) without leaving the caller's transaction."""
    payload = json.loads(row["payload_json"])
    from app.services.topic_memory import _add_fact, _upsert_topic

    topic = _upsert_topic(
        conn,
        str(user["id"]),
        str(payload.get("topic", "")),
        summary=str(payload.get("summary") or "") or None,
        source="AI 제안",
    )
    fact = _add_fact(
        conn,
        str(user["id"]),
        str(topic["id"]),
        str(payload.get("content", "")),
        source="AI 제안 (사용자 승인)",
    )
    result = {
        "topic_id": topic["id"],
        "topic": topic["name"],
        "fact_id": fact["id"],
        "message": "승인한 기억을 주제에 누적했습니다.",
    }
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False), now, row["id"]),
    )
    audit(
        conn,
        str(user["id"]),
        "approval.executed",
        {
            "approval_id": row["id"],
            "kind": row["kind"],
            "topic_id": topic["id"],
            "tool_call_id": row["tool_call_id"],
        },
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False},
    )


def _episode_memory_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    """Store an approved time-axis episode (#5)."""
    from app.services.topic_memory import _insert_episode

    payload = json.loads(row["payload_json"])
    started_at = datetime.fromisoformat(str(payload["started_at"]).replace("Z", "+00:00"))
    ended_at = datetime.fromisoformat(str(payload["ended_at"]).replace("Z", "+00:00"))
    if started_at.tzinfo is None or ended_at.tzinfo is None:
        raise HTTPException(status_code=400, detail="에피소드 시각에는 시간대 정보가 필요합니다.")
    started_text = started_at.astimezone(timezone.utc).isoformat(timespec="seconds")
    ended_text = ended_at.astimezone(timezone.utc).isoformat(timespec="seconds")
    if ended_text < started_text:
        raise HTTPException(status_code=400, detail="에피소드 종료 시각은 시작 시각보다 빠를 수 없습니다.")
    topic_id = None
    if payload.get("topic"):
        from app.services.topic_memory import _upsert_topic

        topic_id = str(_upsert_topic(conn, str(user["id"]), str(payload["topic"]), source="AI 제안")["id"])
    episode_id = _insert_episode(
        conn,
        str(user["id"]),
        title=str(payload.get("title", ""))[:160],
        tldr=str(payload.get("tldr", ""))[:2000],
        body=str(payload.get("body", ""))[: config.memory_episode_body_max_chars()],
        started_at=started_text,
        ended_at=ended_text,
        conversation_id=payload.get("conversation_id"),
        topic_id=topic_id,
        message_count=0,
        source="AI 제안 (사용자 승인)",
    )
    result = {"episode_id": episode_id, "message": "승인한 에피소드를 기억에 저장했습니다."}
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status='approved',result_json=?,updated_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False), now, row["id"]),
    )
    audit(
        conn,
        str(user["id"]),
        "approval.executed",
        {"approval_id": row["id"], "kind": row["kind"], "episode_id": episode_id, "tool_call_id": row["tool_call_id"]},
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": "approved", "result": result, "idempotent_replay": False},
    )


# --- P0-6: browser automation approvals -------------------------------------

def _browser_claim(conn: sqlite3.Connection, row: sqlite3.Row, user_id: str, message: str) -> None:
    """Mark the approval processing and release the write lock before acting."""
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status='processing',result_json=?,updated_at=? "
        "WHERE id=? AND user_id=? AND status='pending'",
        (json.dumps({"message": message}, ensure_ascii=False), now, row["id"], user_id),
    )
    if conn.execute("SELECT changes()").fetchone()[0] != 1:
        raise HTTPException(status_code=409, detail="이 승인 요청은 이미 처리 중이거나 처리됐습니다.")
    conn.commit()


def _browser_finish(
    conn: sqlite3.Connection, row: sqlite3.Row, user_id: str, status: str, result: dict[str, Any],
) -> ApprovalExecution:
    now = iso_now()
    conn.execute(
        "UPDATE approvals SET status=?,result_json=?,updated_at=? WHERE id=? AND user_id=? AND status='processing'",
        (status, json.dumps(result, ensure_ascii=False), now, row["id"], user_id),
    )
    audit(
        conn,
        user_id,
        "approval.executed" if status == "approved" else "approval.failed",
        {
            "approval_id": row["id"],
            "kind": row["kind"],
            "tool_call_id": row["tool_call_id"],
            "ok": status == "approved",
        },
    )
    return ApprovalExecution(
        response={"id": row["id"], "status": status, "result": result, "idempotent_replay": False},
    )


def _browser_payload(row: sqlite3.Row) -> dict[str, Any]:
    if not config.browser_enabled():
        raise HTTPException(status_code=409, detail="브라우저 자동화가 꺼져 있습니다. 새 승인 요청을 만들 수 없습니다.")
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="브라우저 승인 요청의 형식이 올바르지 않습니다.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="브라우저 승인 요청의 형식이 올바르지 않습니다.")
    return payload


def _browser_action(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    user: dict[str, Any],
    action: Callable[[], dict[str, Any]],
    pending_message: str,
    success_message: str,
) -> ApprovalExecution:
    payload = _browser_payload(row)
    user_id = str(user["id"])
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise HTTPException(status_code=400, detail="브라우저 승인 요청의 세션 정보가 없습니다.")
    _browser_claim(conn, row, user_id, pending_message)
    from app.services import browser_session

    try:
        detail = action()
        result = {"message": success_message, **detail}
        status = "approved"
    except browser_session.BrowserError as exc:
        result = {"message": str(exc), "error": True}
        status = "failed"
    except HTTPException as exc:
        result = {"message": str(exc.detail), "error": True}
        status = "failed"
    except Exception:
        result = {"message": "브라우저 작업을 실행하지 못했습니다.", "error": True}
        status = "failed"
    return _browser_finish(conn, row, user_id, status, result)


def _browser_click_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = _browser_payload(row)
    ref = payload.get("ref")
    if not isinstance(ref, str) or not ref:
        raise HTTPException(status_code=400, detail="브라우저 클릭 승인 요청의 요소 정보가 없습니다.")
    from app.services import browser_session

    expected = {
        "name": str(payload.get("element_name") or ""),
        "tag": str(payload.get("element_tag") or ""),
        "href": str(payload.get("element_href") or ""),
    }

    def act() -> dict[str, Any]:
        browser_session.SESSIONS.ensure_element_unchanged(str(user["id"]), str(payload["session_id"]), ref, expected)
        return browser_session.SESSIONS.click(str(user["id"]), str(payload["session_id"]), ref)

    return _browser_action(
        conn, row, user,
        act,
        "승인된 클릭을 실행 중입니다.",
        "승인한 요소를 클릭했습니다.",
    )


def _browser_type_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = _browser_payload(row)
    ref = payload.get("ref")
    text = payload.get("text")
    if not isinstance(ref, str) or not ref or not isinstance(text, str):
        raise HTTPException(status_code=400, detail="브라우저 입력 승인 요청의 형식이 올바르지 않습니다.")
    from app.services import browser_session

    expected = {
        "name": str(payload.get("element_name") or ""),
        "tag": str(payload.get("element_tag") or ""),
    }

    def act() -> dict[str, Any]:
        browser_session.SESSIONS.ensure_element_unchanged(str(user["id"]), str(payload["session_id"]), ref, expected)
        return browser_session.SESSIONS.type_text(str(user["id"]), str(payload["session_id"]), ref, text)

    return _browser_action(
        conn, row, user,
        act,
        "승인된 입력을 실행 중입니다.",
        "승인한 텍스트를 입력했습니다.",
    )


def _browser_fill_secret_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = _browser_payload(row)
    login_id = payload.get("login_id")
    field = payload.get("field")
    ref = payload.get("ref")
    if not isinstance(login_id, str) or not login_id or not isinstance(ref, str) or not ref:
        raise HTTPException(status_code=400, detail="금고 값 입력 승인 요청의 형식이 올바르지 않습니다.")
    if field not in {"password", "totp"}:
        raise HTTPException(status_code=400, detail="금고 값 입력 승인 요청의 필드가 올바르지 않습니다.")
    from app.services import browser_session

    expected = {
        "name": str(payload.get("element_name") or ""),
        "tag": str(payload.get("element_tag") or ""),
    }

    def act() -> dict[str, Any]:
        # Same page-change check as click/type: the approved ref must still be the field
        # shown on the card, otherwise the secret could land in a different input.
        browser_session.SESSIONS.ensure_element_unchanged(str(user["id"]), str(payload["session_id"]), ref, expected)
        return browser_session.SESSIONS.fill_secret(
            str(user["id"]), str(payload["session_id"]), login_id=login_id, field=str(field), ref=ref,
        )

    return _browser_action(
        conn, row, user,
        act,
        "승인된 금고 값을 페이지에 입력 중입니다.",
        "승인한 금고 값을 페이지에 입력했습니다.",
    )


def _browser_handover_handler(conn: sqlite3.Connection, row: sqlite3.Row, user: dict[str, Any]) -> ApprovalExecution:
    payload = _browser_payload(row)
    from app.services import browser_session

    return _browser_action(
        conn, row, user,
        lambda: browser_session.SESSIONS.confirm_handover(str(user["id"]), str(payload["session_id"]), str(row["id"])),
        "핸드오프 승인을 반영하는 중입니다.",
        "사용자가 확인했습니다. browser_resume으로 작업을 이어갈 수 있습니다.",
    )


APPROVAL_HANDLERS = ApprovalHandlerRegistry()
APPROVAL_HANDLERS.register("memory.propose", _memory_proposal_handler)
APPROVAL_HANDLERS.register("memory.topic", _topic_memory_handler)
APPROVAL_HANDLERS.register("memory.episode", _episode_memory_handler)
APPROVAL_HANDLERS.register("image.generate", _image_generation_handler)
APPROVAL_HANDLERS.register("calendar.create", _calendar_create_handler)
APPROVAL_HANDLERS.register("code.run", _code_run_handler)

APPROVAL_HANDLERS.register("mcp.call", _mcp_call_handler)

APPROVAL_HANDLERS.register("schedule.create", _schedule_create_handler)

APPROVAL_HANDLERS.register("browser.click", _browser_click_handler)
APPROVAL_HANDLERS.register("browser.type", _browser_type_handler)
APPROVAL_HANDLERS.register("browser.fill_secret", _browser_fill_secret_handler)
APPROVAL_HANDLERS.register("browser.handover", _browser_handover_handler)


def _record_approval_failure(user_id: str, approval_id: str, kind: str, tool_call_id: str | None) -> None:
    with get_db() as conn:
        audit(
            conn,
            user_id,
            "approval.failed",
            {"approval_id": approval_id, "kind": kind, "tool_call_id": tool_call_id},
        )


def list_approvals(user_id: str) -> list[dict[str, Any]]:
    config.approval_policy()
    now = _now()
    now_text = _timestamp(now)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM approvals WHERE user_id=? ORDER BY created_at DESC LIMIT 100", (user_id,)
        ).fetchall()
        for row in rows:
            if row["status"] == "pending" and _is_expired(row["expires_at"], now):
                conn.execute(
                    "UPDATE approvals SET status='expired',updated_at=? WHERE id=? AND user_id=? AND status='pending'",
                    (now_text, row["id"], user_id),
                )
                audit(
                    conn,
                    user_id,
                    "approval.expired",
                    {"approval_id": row["id"], "kind": row["kind"], "tool_call_id": row["tool_call_id"]},
                )
        rows = conn.execute(
            "SELECT id,kind,payload_json,status,result_json,created_at,updated_at,tool_call_id,conversation_id,"
            "expires_at,influenced_by_untrusted FROM approvals WHERE user_id=? ORDER BY created_at DESC LIMIT 100",
            (user_id,),
        ).fetchall()
    return [
        {
            **dict(row),
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]),
            "influenced_by_untrusted": bool(row["influenced_by_untrusted"]),
        }
        for row in rows
    ]


def approve_approval(
    approval_id: str,
    user: dict[str, Any],
    *,
    memory_indexer: Callable[[str, str], Any] | None = None,
) -> dict[str, Any]:
    config.approval_policy()
    user_id = str(user["id"])
    expired = False
    execution: ApprovalExecution | None = None
    failure: Exception | None = None
    failure_kind = "unknown"
    failure_tool_call_id: str | None = None
    response: dict[str, Any] | None = None

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM approvals WHERE id=? AND user_id=?", (approval_id, user_id)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="승인 요청을 찾을 수 없습니다.")
        failure_kind = str(row["kind"])
        failure_tool_call_id = row["tool_call_id"]
        if row["status"] == "approved":
            response = {
                "id": approval_id,
                "status": "approved",
                "result": json.loads(row["result_json"]),
                "idempotent_replay": True,
            }
        elif row["status"] == "expired":
            expired = True
        elif row["status"] == "pending" and _is_expired(row["expires_at"], _now()):
            conn.execute(
                "UPDATE approvals SET status='expired',updated_at=? WHERE id=? AND user_id=? AND status='pending'",
                (_timestamp(_now()), approval_id, user_id),
            )
            audit(
                conn,
                user_id,
                "approval.expired",
                {"approval_id": approval_id, "kind": row["kind"], "tool_call_id": row["tool_call_id"]},
            )
            expired = True
        elif row["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"이미 처리된 요청입니다: {row['status']}")
        else:
            try:
                handler = APPROVAL_HANDLERS.get(str(row["kind"]))
                execution = handler(conn, row, user)
            except Exception as exc:
                conn.rollback()
                failure = exc

    if expired:
        raise HTTPException(status_code=410, detail="승인 요청이 만료되었습니다. 새 요청을 만들어 주세요.")
    if failure is not None:
        _record_approval_failure(user_id, approval_id, failure_kind, failure_tool_call_id)
        raise failure
    if response is not None:
        return response
    if execution is None:
        raise HTTPException(status_code=500, detail="승인 요청을 처리하지 못했습니다.")
    if execution.memory_to_index:
        if memory_indexer is None:
            from app.services.memory_index import index_memory

            memory_indexer = index_memory
        memory_indexer(execution.memory_to_index, user_id)
    if execution.image_request is not None:
        return _run_image_approval(approval_id, user, execution)
    return execution.response or {"id": approval_id, "status": "approved", "result": {}, "idempotent_replay": False}


def _run_image_approval(
    approval_id: str, user: dict[str, Any], execution: ApprovalExecution
) -> dict[str, Any]:
    from app.routers import system as system_routes
    from app.shared import ImageInput

    image_request = execution.image_request or {}
    try:
        generated = system_routes.generate_image(
            ImageInput(
                prompt=image_request["prompt"],
                size=image_request["size"],
                model=image_request["model"],
            ),
            user,
        )
    except HTTPException as exc:
        result = {"message": "승인한 이미지 요청을 완료하지 못했습니다.", "detail": str(exc.detail)[:300]}
        with get_db() as conn:
            conn.execute(
                "UPDATE approvals SET status='failed',result_json=?,updated_at=? "
                "WHERE id=? AND user_id=? AND status='processing'",
                (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]),
            )
            audit(
                conn,
                user["id"],
                "approval.failed",
                {"approval_id": approval_id, "kind": "image.generate", "tool_call_id": execution.tool_call_id},
            )
        raise
    except Exception:
        result = {"message": "승인한 이미지 요청을 완료하지 못했습니다."}
        with get_db() as conn:
            conn.execute(
                "UPDATE approvals SET status='failed',result_json=?,updated_at=? "
                "WHERE id=? AND user_id=? AND status='processing'",
                (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]),
            )
            audit(
                conn,
                user["id"],
                "approval.failed",
                {"approval_id": approval_id, "kind": "image.generate", "tool_call_id": execution.tool_call_id},
            )
        raise HTTPException(status_code=502, detail=result["message"])

    result = {"image_id": generated["id"], "url": generated["url"], "message": "승인한 이미지가 생성됐습니다."}
    with get_db() as conn:
        conn.execute(
            "UPDATE approvals SET status='approved',result_json=?,updated_at=? "
            "WHERE id=? AND user_id=? AND status='processing'",
            (json.dumps(result, ensure_ascii=False), iso_now(), approval_id, user["id"]),
        )
        audit(
            conn,
            user["id"],
            "approval.executed",
            {
                "approval_id": approval_id,
                "kind": "image.generate",
                "image_id": generated["id"],
                "tool_call_id": execution.tool_call_id,
            },
        )
    return {"id": approval_id, "status": "approved", "result": result, "idempotent_replay": False}


def reject_approval(approval_id: str, user_id: str) -> dict[str, Any]:
    config.approval_policy()
    expired = False
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id,kind,status,tool_call_id,expires_at FROM approvals WHERE id=? AND user_id=?",
            (approval_id, user_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="승인 요청을 찾을 수 없습니다.")
        if row["status"] == "rejected":
            return {"id": approval_id, "status": "rejected", "idempotent_replay": True}
        if row["status"] == "pending" and _is_expired(row["expires_at"], _now()):
            now = _timestamp(_now())
            conn.execute(
                "UPDATE approvals SET status='expired',updated_at=? WHERE id=? AND user_id=? AND status='pending'",
                (now, approval_id, user_id),
            )
            audit(
                conn,
                user_id,
                "approval.expired",
                {"approval_id": approval_id, "kind": row["kind"], "tool_call_id": row["tool_call_id"]},
            )
            expired = True
        elif row["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"이미 처리된 요청입니다: {row['status']}")
        else:
            conn.execute(
                "UPDATE approvals SET status='rejected',updated_at=? WHERE id=?", (iso_now(), approval_id)
            )
            audit(
                conn,
                user_id,
                "approval.rejected",
                {"approval_id": approval_id, "kind": row["kind"], "tool_call_id": row["tool_call_id"]},
            )
    if expired:
        raise HTTPException(status_code=410, detail="승인 요청이 만료되었습니다. 새 요청을 만들어 주세요.")
    return {"id": approval_id, "status": "rejected", "idempotent_replay": False}
