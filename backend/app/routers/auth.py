from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.config import (
    auth_cookie_secure,
    auth_lockout_seconds,
    auth_rate_limit_failures,
    auth_rate_limit_window_seconds,
    auth_trust_proxy,
    auth_trusted_proxy_hops,
    signup_mode,
)
from app.database import get_db
from app.deps import current_user, security
from app.shared import (
    AuthInput,
    CSRF_COOKIE_NAME,
    PreferencesInput,
    SESSION_COOKIE_NAME,
    audit,
    iso_now,
    new_session,
    password_hash,
    password_matches,
    session_expiry,
    utc_now,
)

router = APIRouter()

@router.get("/api/auth/config")
def get_auth_config(response: Response) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    return {"signup_mode": signup_mode()}


class SlidingWindowRateLimiter:
    """Thread-safe per-key failed-attempt window with a temporary lockout."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: int = 600,
        lockout_seconds: int = 900,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 50_000,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = max(1, int(window_seconds))
        self.lockout_seconds = max(1, int(lockout_seconds))
        self.clock = clock
        self.max_keys = max(1, int(max_keys))
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def _prune_key(self, key: str, now: float) -> None:
        failures = self._failures.get(key)
        if failures is not None:
            cutoff = now - self.window_seconds
            while failures and failures[0] <= cutoff:
                failures.popleft()
            if not failures:
                self._failures.pop(key, None)
        if self._locked_until.get(key, 0.0) <= now:
            self._locked_until.pop(key, None)

    def retry_after(self, key: str) -> int:
        now = self.clock()
        with self._lock:
            self._prune_key(key, now)
            remaining = self._locked_until.get(key, 0.0) - now
            return max(1, math.ceil(remaining)) if remaining > 0 else 0

    def record_failure(self, key: str) -> None:
        now = self.clock()
        with self._lock:
            self._prune_key(key, now)
            if key not in self._failures and len(self._failures) >= self.max_keys:
                oldest = next(iter(self._failures))
                self._failures.pop(oldest, None)
                self._locked_until.pop(oldest, None)
            failures = self._failures.setdefault(key, deque())
            failures.append(now)
            if len(failures) >= self.max_failures:
                self._locked_until[key] = now + self.lockout_seconds

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


rate_limiter = SlidingWindowRateLimiter(
    max_failures=auth_rate_limit_failures(),
    window_seconds=auth_rate_limit_window_seconds(),
    lockout_seconds=auth_lockout_seconds(),
)


class InviteCreateInput(BaseModel):
    expires_in_seconds: int = Field(default=7 * 24 * 60 * 60, ge=60, le=90 * 24 * 60 * 60)


class PasswordChangeInput(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class InviteRejected(Exception):
    pass


def _normalized_email(email: str) -> str:
    return email.strip().casefold()


def _client_ip(request: Request) -> str:
    direct = request.client.host if request.client else "unknown"
    candidate = direct
    if auth_trust_proxy():
        forwarded = request.headers.get("x-forwarded-for", "")
        chain = [value.strip() for value in forwarded.split(",") if value.strip()]
        trusted_hops = auth_trusted_proxy_hops()
        if len(chain) >= trusted_hops:
            candidate = chain[-trusted_hops]
    try:
        return ipaddress.ip_address(candidate).compressed
    except ValueError:
        try:
            return ipaddress.ip_address(direct).compressed
        except ValueError:
            return (direct or "unknown").strip().lower()[:128]


def _rate_key(request: Request, email: str) -> str:
    return f"{_client_ip(request)}|{_normalized_email(email)}"


def _check_rate_limit(key: str) -> None:
    retry_after = rate_limiter.retry_after(key)
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail="인증 요청이 일시적으로 제한되었습니다. 잠시 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry_after)},
        )


def _record_failure(key: str) -> None:
    rate_limiter.record_failure(key)


def _set_auth_cookies(response: Response, request: Request, token: str, expires_at: datetime) -> None:
    secure = auth_cookie_secure(request)
    max_age = max(0, int((expires_at - utc_now()).total_seconds()))
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=max_age,
        expires=expires_at,
        path="/",
        secure=secure,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        CSRF_COOKIE_NAME,
        secrets.token_urlsafe(32),
        max_age=max_age,
        expires=expires_at,
        path="/",
        secure=secure,
        httponly=False,
        samesite="lax",
    )


def _clear_auth_cookies(response: Response, request: Request) -> None:
    secure = auth_cookie_secure(request)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=secure, httponly=True, samesite="lax")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", secure=secure, httponly=False, samesite="lax")


@router.post("/api/auth/signup")
def signup(payload: AuthInput, request: Request, response: Response) -> dict[str, Any]:
    email = _normalized_email(str(payload.email))
    key = _rate_key(request, email)
    _check_rate_limit(key)

    mode = signup_mode()
    if mode == "closed":
        _record_failure(key)
        raise HTTPException(status_code=403, detail="현재 가입이 허용되지 않습니다.")

    invite_code = getattr(payload, "invite_code", None)
    if mode == "invite" and not invite_code:
        _record_failure(key)
        raise HTTPException(status_code=403, detail="초대 코드가 유효하지 않거나 만료되었습니다.")

    user_id = secrets.token_hex(16)
    now = iso_now()
    encoded_password = password_hash(payload.password)
    invite_hash = hashlib.sha256(invite_code.encode()).hexdigest() if mode == "invite" else None
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing_user = conn.execute(
                "SELECT 1 FROM users WHERE email=? COLLATE NOCASE LIMIT 1",
                (email,),
            ).fetchone()
            if existing_user:
                raise sqlite3.IntegrityError("normalized email already exists")

            if invite_hash:
                invitation = conn.execute(
                    "SELECT 1 FROM signup_invites WHERE code_hash=? AND used_at IS NULL AND expires_at>?",
                    (invite_hash, now),
                ).fetchone()
                if not invitation:
                    raise InviteRejected

            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, email, encoded_password, now),
            )
            if invite_hash:
                used = conn.execute(
                    "UPDATE signup_invites SET used_by=?,used_at=? "
                    "WHERE code_hash=? AND used_at IS NULL AND expires_at>?",
                    (user_id, now, invite_hash, now),
                )
                if used.rowcount != 1:
                    raise InviteRejected
            conn.execute(
                "INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) VALUES(?, 'demo-calendar', 0, ?, ?)",
                (user_id, json.dumps(["일정 읽기", "일정 생성"], ensure_ascii=False), now),
            )
            token = new_session(conn, user_id)
            expires_at = session_expiry(conn, token)
            audit(conn, user_id, "account.created")
    except InviteRejected:
        _record_failure(key)
        raise HTTPException(status_code=403, detail="초대 코드가 유효하지 않거나 만료되었습니다.")
    except sqlite3.IntegrityError:
        _record_failure(key)
        raise HTTPException(status_code=409, detail="가입을 완료할 수 없습니다. 입력 정보를 확인해 주세요.")

    rate_limiter.clear(key)
    _set_auth_cookies(response, request, token, expires_at)
    return {"token": token, "user": {"id": user_id, "email": email, "memory_enabled": True}}


@router.post("/api/auth/login")
def login(payload: AuthInput, request: Request, response: Response) -> dict[str, Any]:
    email = _normalized_email(str(payload.email))
    key = _rate_key(request, email)
    _check_rate_limit(key)

    with get_db() as conn:
        user = conn.execute(
            "SELECT id,email,password_hash,memory_enabled FROM users WHERE email=? COLLATE NOCASE",
            (email,),
        ).fetchone()
        if not user or not password_matches(payload.password, user["password_hash"]):
            _record_failure(key)
            raise HTTPException(status_code=401, detail="이메일 또는 비밀번호가 올바르지 않습니다.")
        token = new_session(conn, user["id"])
        expires_at = session_expiry(conn, token)
        audit(conn, user["id"], "auth.login")

    rate_limiter.clear(key)
    _set_auth_cookies(response, request, token, expires_at)
    return {"token": token, "user": {"id": user["id"], "email": user["email"], "memory_enabled": bool(user["memory_enabled"])}}


@router.post("/api/auth/logout")
def logout(
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, str]:
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    with get_db() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
        audit(conn, user["id"], "auth.logout")
    _clear_auth_cookies(response, request)
    return {"status": "ok"}


@router.post("/api/auth/password")
def change_password(
    payload: PasswordChangeInput,
    user: dict[str, Any] = Depends(current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, str]:
    current_token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
        if not row or not password_matches(payload.current_password, row["password_hash"]):
            audit(conn, user["id"], "auth.password_change_failed")
            invalid_password = True
        else:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash(payload.new_password), user["id"]))
            conn.execute(
                "DELETE FROM sessions WHERE user_id=? AND token_hash<>?",
                (user["id"], current_token_hash),
            )
            audit(conn, user["id"], "auth.password_changed")
            invalid_password = False
    if invalid_password:
        raise HTTPException(status_code=401, detail="현재 비밀번호가 올바르지 않습니다.")
    return {"status": "ok"}


@router.post("/api/auth/logout-all")
def logout_all(request: Request, response: Response, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
        revoked = conn.execute("SELECT changes()").fetchone()[0]
        audit(conn, user["id"], "auth.logout_all", {"revoked_sessions": revoked})
    _clear_auth_cookies(response, request)
    return {"status": "ok", "revoked_sessions": revoked}


@router.post("/api/admin/invites", status_code=201)
def create_invite(
    payload: InviteCreateInput,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")

    code = secrets.token_urlsafe(32)
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    created_at = utc_now()
    expires_at = created_at + timedelta(seconds=payload.expires_in_seconds)
    created_at_text = created_at.isoformat(timespec="seconds")
    expires_at_text = expires_at.isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO signup_invites(code_hash,created_by,expires_at,created_at) VALUES(?,?,?,?)",
            (code_hash, user["id"], expires_at_text, created_at_text),
        )
        audit(conn, user["id"], "auth.invite_created", {"expires_at": expires_at_text})
    return {"code": code, "expires_at": expires_at_text}


@router.get("/api/me")
def get_me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"id": user["id"], "email": user["email"], "memory_enabled": bool(user["memory_enabled"]), "role": user["role"]}


@router.patch("/api/me/preferences")
def update_preferences(payload: PreferencesInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("UPDATE users SET memory_enabled=? WHERE id=?", (int(payload.memory_enabled), user["id"]))
        audit(conn, user["id"], "memory.preference_changed", {"enabled": payload.memory_enabled})
    return {"memory_enabled": payload.memory_enabled}
