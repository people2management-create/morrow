from __future__ import annotations

import secrets
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException

from app.database import get_db
from app.deps import current_user
from app.services.memory_index import delete_memory_vectors, index_memory
from app.shared import MemoryInput, MemoryUpdate, audit, iso_now

router = APIRouter()

_MEMORY_FIELDS = "id,content,source,created_at,updated_at,kind,status,source_message_id,last_used_at,use_count"


@router.get("/api/memories")
def list_memories(
    status: Literal["active", "proposed", "archived"] = "active",
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT m.id,m.content,m.source,m.created_at,m.updated_at,m.kind,m.status,"
            "m.source_message_id,m.last_used_at,m.use_count,c.id AS source_conversation_id,"
            "t.id AS topic_id,t.name AS topic_name "
            "FROM memories m "
            "LEFT JOIN messages sm ON sm.id=m.source_message_id AND sm.role='user' "
            "LEFT JOIN conversations c ON c.id=sm.conversation_id AND c.user_id=m.user_id "
            "LEFT JOIN memory_topics t ON t.id=m.topic_id "
            "WHERE m.user_id=? AND m.status=? ORDER BY m.updated_at DESC,m.id",
            (user["id"], status),
        ).fetchall()
    return [dict(row) for row in rows]


@router.post("/api/memories")
def add_memory(payload: MemoryInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    memory_id = secrets.token_hex(16)
    now = iso_now()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO memories(id,user_id,content,source,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (memory_id, user["id"], payload.content.strip(), payload.source, now, now),
        )
        audit(conn, user["id"], "memory.created", {"memory_id": memory_id})
    index_memory(memory_id, str(user["id"]))
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories WHERE id=? AND user_id=?",
            (memory_id, user["id"]),
        ).fetchone()
    return dict(row)


@router.put("/api/memories/{memory_id}")
def update_memory(
    memory_id: str,
    payload: MemoryUpdate,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"])
        ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
        delete_memory_vectors(conn, memory_id)
        conn.execute(
            "UPDATE memories SET content=?,updated_at=? WHERE id=? AND user_id=?",
            (payload.content.strip(), iso_now(), memory_id, user["id"]),
        )
        audit(conn, user["id"], "memory.updated", {"memory_id": memory_id})
    index_memory(memory_id, str(user["id"]))
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories WHERE id=? AND user_id=?",
            (memory_id, user["id"]),
        ).fetchone()
    return dict(row)


@router.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"])
        ).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
        delete_memory_vectors(conn, memory_id)
        conn.execute("DELETE FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"]))
        audit(conn, user["id"], "memory.deleted", {"memory_id": memory_id})
    return {"status": "deleted"}


@router.post("/api/memories/{memory_id}/accept")
def accept_memory_proposal(memory_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"])
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="기억 제안을 찾을 수 없습니다.")
        if row["status"] != "proposed":
            raise HTTPException(status_code=409, detail="이미 처리된 기억 제안입니다.")
        changed = conn.execute(
            "UPDATE memories SET status='active',updated_at=? "
            "WHERE id=? AND user_id=? AND status='proposed'",
            (iso_now(), memory_id, user["id"]),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="이미 처리된 기억 제안입니다.")
        audit(conn, user["id"], "memory.accepted", {"memory_id": memory_id})
    index_memory(memory_id, str(user["id"]))
    # An accepted fact joins its topic here; the topic itself is not created earlier.
    from app.services.topic_memory import link_accepted_memory

    link_accepted_memory(memory_id, str(user["id"]))
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories WHERE id=? AND user_id=?",
            (memory_id, user["id"]),
        ).fetchone()
    return dict(row)


@router.post("/api/memories/{memory_id}/reject")
def reject_memory_proposal(memory_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"])
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="기억 제안을 찾을 수 없습니다.")
        if row["status"] != "proposed":
            raise HTTPException(status_code=409, detail="이미 처리된 기억 제안입니다.")
        changed = conn.execute(
            "UPDATE memories SET status='archived',updated_at=? "
            "WHERE id=? AND user_id=? AND status='proposed'",
            (iso_now(), memory_id, user["id"]),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="이미 처리된 기억 제안입니다.")
        audit(conn, user["id"], "memory.rejected", {"memory_id": memory_id})
        result = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories WHERE id=? AND user_id=?",
            (memory_id, user["id"]),
        ).fetchone()
    return dict(result)
