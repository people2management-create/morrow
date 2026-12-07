from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException

from app.shared import *
from app.services.memory_index import delete_memory_vectors, index_memory

router = APIRouter()
_MEMORY_FIELDS = "id,content,source,created_at,updated_at,kind,status,source_message_id,last_used_at,use_count"


@router.get("/api/memories")
def list_memories(
    status: Literal["active", "proposed", "archived"] = "active",
    user: dict[str, Any] = Depends(current_user),
) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories WHERE user_id=? AND status=? "
            "ORDER BY updated_at DESC,id",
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
