from __future__ import annotations

from fastapi import APIRouter
from app.shared import *

router = APIRouter()

@router.post("/api/auth/signup")
def signup(payload: AuthInput) -> dict[str, Any]:
    email = str(payload.email).lower()
    user_id = secrets.token_hex(16)
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, email, password_hash(payload.password), iso_now()),
            )
            conn.execute(
                "INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) VALUES(?, 'demo-calendar', 0, ?, ?)",
                (user_id, json.dumps(["일정 읽기", "일정 생성"], ensure_ascii=False), iso_now()),
            )
            token = new_session(conn, user_id)
            audit(conn, user_id, "account.created")
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="이미 등록된 이메일입니다.")
    return {"token": token, "user": {"id": user_id, "email": email, "memory_enabled": True}}


@router.post("/api/auth/login")
def login(payload: AuthInput) -> dict[str, Any]:
    with get_db() as conn:
        user = conn.execute("SELECT id,email,password_hash,memory_enabled FROM users WHERE email=?", (str(payload.email).lower(),)).fetchone()
        if not user or not password_matches(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="이메일 또는 비밀번호가 올바르지 않습니다.")
        token = new_session(conn, user["id"])
        audit(conn, user["id"], "auth.login")
    return {"token": token, "user": {"id": user["id"], "email": user["email"], "memory_enabled": bool(user["memory_enabled"])}}


@router.post("/api/auth/logout")
def logout(user: dict[str, Any] = Depends(current_user), credentials: HTTPAuthorizationCredentials | None = Depends(security)) -> dict[str, str]:
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    with get_db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
        audit(conn, user["id"], "auth.logout")
    return {"status": "ok"}


@router.get("/api/me")
def get_me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"id": user["id"], "email": user["email"], "memory_enabled": bool(user["memory_enabled"])}


@router.patch("/api/me/preferences")
def update_preferences(payload: PreferencesInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("UPDATE users SET memory_enabled=? WHERE id=?", (int(payload.memory_enabled), user["id"]))
        audit(conn, user["id"], "memory.preference_changed", {"enabled": payload.memory_enabled})
    return {"memory_enabled": payload.memory_enabled}
