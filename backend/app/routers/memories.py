from __future__ import annotations

from fastapi import APIRouter
from app.shared import *

router = APIRouter()

@router.get("/api/memories")
def list_memories(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT id,content,source,created_at,updated_at FROM memories WHERE user_id=? ORDER BY updated_at DESC", (user["id"],)).fetchall()
    return [dict(row) for row in rows]


@router.post("/api/memories")
def add_memory(payload: MemoryInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    memory_id = secrets.token_hex(16)
    now = iso_now()
    with get_db() as conn:
        conn.execute("INSERT INTO memories(id,user_id,content,source,created_at,updated_at) VALUES(?,?,?,?,?,?)", (memory_id, user["id"], payload.content.strip(), payload.source, now, now))
        audit(conn, user["id"], "memory.created", {"memory_id": memory_id})
    return {"id": memory_id, "content": payload.content.strip(), "source": payload.source, "created_at": now, "updated_at": now}


@router.put("/api/memories/{memory_id}")
def update_memory(memory_id: str, payload: MemoryUpdate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        cur = conn.execute("UPDATE memories SET content=?,updated_at=? WHERE id=? AND user_id=?", (payload.content.strip(), iso_now(), memory_id, user["id"]))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
        row = conn.execute("SELECT id,content,source,created_at,updated_at FROM memories WHERE id=?", (memory_id,)).fetchone()
        audit(conn, user["id"], "memory.updated", {"memory_id": memory_id})
    return dict(row)


@router.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"]))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="기억을 찾을 수 없습니다.")
        audit(conn, user["id"], "memory.deleted", {"memory_id": memory_id})
    return {"status": "deleted"}
