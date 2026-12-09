from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app import config
from app.database import get_db
from app.deps import current_user, owned_conversation
from app.services.conversation_summary import compact_conversation
from app.services.conversation_search import search_conversations
from app.shared import audit, iso_now

router = APIRouter()

@router.get("/api/conversations")
def list_conversations(q: str = "", user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    query = q.strip()
    with get_db() as conn:
        if query:
            rows = conn.execute(
                "SELECT DISTINCT c.id,c.title,c.created_at,c.updated_at FROM conversations c LEFT JOIN messages m ON m.conversation_id=c.id WHERE c.user_id=? AND (c.title LIKE ? OR m.content LIKE ?) ORDER BY c.updated_at DESC LIMIT 100",
                (user["id"], f"%{query}%", f"%{query}%"),
            ).fetchall()
        else:
            rows = conn.execute("SELECT id,title,created_at,updated_at FROM conversations WHERE user_id=? ORDER BY updated_at DESC LIMIT 100", (user["id"],)).fetchall()
    return [dict(row) for row in rows]


@router.post("/api/conversations")
def create_conversation(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    conversation_id = secrets.token_hex(16)
    with get_db() as conn:
        conn.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)", (conversation_id, user["id"], "새 대화", iso_now(), iso_now()))
    return {"id": conversation_id, "title": "새 대화"}


@router.get("/api/conversations/{conversation_id}/messages")
def get_messages(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        owned_conversation(conn, conversation_id, user["id"])
        rows = conn.execute("SELECT id,role,content,sources_json,status,created_at,memory_ids_json FROM messages WHERE conversation_id=? ORDER BY created_at", (conversation_id,)).fetchall()
        tool_rows = conn.execute(
            "SELECT message_id,event_json FROM tool_calls WHERE conversation_id=? AND user_id=? AND message_id IS NOT NULL ORDER BY created_at",
            (conversation_id, user["id"]),
        ).fetchall()
    events_by_message: dict[str, list[dict[str, Any]]] = {}
    for tool_row in tool_rows:
        try:
            event = json.loads(tool_row["event_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict):
            events_by_message.setdefault(tool_row["message_id"], []).append(event)
    messages = []
    for row in rows:
        try:
            memory_ids = json.loads(row["memory_ids_json"] or "[]")
        except (TypeError, ValueError):
            memory_ids = []
        if not isinstance(memory_ids, list):
            memory_ids = []
        message = {key: value for key, value in dict(row).items() if key not in {"sources_json", "memory_ids_json"}}
        message["memory_ids"] = [str(memory_id) for memory_id in memory_ids[:20] if isinstance(memory_id, str)]
        message["sources"] = json.loads(row["sources_json"])
        if row["id"] in events_by_message:
            message["tool_events"] = events_by_message[row["id"]]
        messages.append(message)
    return messages


@router.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        owned_conversation(conn, conversation_id, user["id"])
        conn.execute("DELETE FROM tool_calls WHERE conversation_id=? AND user_id=?", (conversation_id, user["id"]))
        conn.execute(
            "DELETE FROM approvals WHERE conversation_id=? AND user_id=? "
            "AND status IN ('pending','expired','rejected','failed')",
            (conversation_id, user["id"]),
        )
        conn.execute(
            "UPDATE approvals SET conversation_id=NULL WHERE conversation_id=? AND user_id=?",
            (conversation_id, user["id"]),
        )
        conn.execute("DELETE FROM conversations WHERE id=? AND user_id=?", (conversation_id, user["id"]))
        audit(conn, user["id"], "conversation.deleted", {"conversation_id": conversation_id})
    return {"status": "deleted"}


@router.post("/api/conversations/{conversation_id}/compact")
def compact_owned_conversation(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return compact_conversation(conversation_id, str(user["id"]))


@router.get("/api/search/conversations")
def search_conversation_messages(
    q: str = Query(..., min_length=2, max_length=200),
    limit: int = Query(default=config.conversation_search_default_limit(), ge=1, le=20),
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="검색어는 공백을 제외하고 2자 이상 입력해 주세요.")
    return search_conversations(user["id"], query, limit)
