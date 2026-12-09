from __future__ import annotations

import hashlib
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials

from app.config import auth_allow_bearer, auth_bearer_audit
from app.database import get_db

logger = logging.getLogger("morrow.backend")

SESSION_COOKIE_NAME = "morrow_session"
CSRF_COOKIE_NAME = "morrow_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

def _session_token_is_active(token: str) -> bool:
    from app.shared import utc_now

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute("SELECT expires_at FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
    if not row:
        return False
    try:
        expires_at = datetime.fromisoformat(row["expires_at"])
    except (TypeError, ValueError):
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > utc_now()


class CookieOrBearerAuth:
    """Resolve a valid session cookie first, with explicit Bearer compatibility."""

    def __call__(self, request: Request) -> HTTPAuthorizationCredentials | None:
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        authorization = request.headers.get("authorization", "")
        scheme, _, bearer_token = authorization.partition(" ")
        bearer_token = bearer_token.strip() if scheme.lower() == "bearer" else ""
        bearer_active = bool(
            bearer_token and auth_allow_bearer() and _session_token_is_active(bearer_token)
        )

        if cookie_token and _session_token_is_active(cookie_token):
            if request.method.upper() in _SAFE_METHODS:
                if bearer_active and not request.headers.get(CSRF_HEADER_NAME):
                    return HTTPAuthorizationCredentials(scheme="bearer", credentials=bearer_token)
            elif not request.headers.get(CSRF_HEADER_NAME) and bearer_active:
                return HTTPAuthorizationCredentials(scheme="bearer", credentials=bearer_token)

            if request.method.upper() not in _SAFE_METHODS:
                csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
                csrf_header = request.headers.get(CSRF_HEADER_NAME, "")
                csrf_ok = bool(csrf_cookie and csrf_header) and secrets.compare_digest(
                    csrf_cookie.encode("utf-8"), csrf_header.encode("utf-8")
                )
                if not csrf_ok:
                    # Explicit Bearer clients are not cookie-authenticated and remain CSRF-exempt.
                    if bearer_active:
                        return HTTPAuthorizationCredentials(scheme="bearer", credentials=bearer_token)
                    raise HTTPException(status_code=403, detail="CSRF 토큰이 없거나 올바르지 않습니다.")

                origin = request.headers.get("origin")
                if origin:
                    allowed: set[str] = set()
                    configured_origins = (
                        os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"),
                        os.getenv("AUTH_TRUSTED_ORIGINS", ""),
                    )
                    for origin_list in configured_origins:
                        allowed.update(
                            item.strip().rstrip("/") for item in origin_list.split(",") if item.strip()
                        )
                    if origin.rstrip("/") not in allowed:
                        logger.warning("cookie-authenticated request has unconfigured Origin: %s", origin)
            return HTTPAuthorizationCredentials(scheme="cookie", credentials=cookie_token)

        if bearer_active:
            return HTTPAuthorizationCredentials(scheme="bearer", credentials=bearer_token)
        return None


security = CookieOrBearerAuth()


def _bearer_route_prefix(path: str) -> str:
    """Route prefix for the audit: the first two path segments, never the query."""
    segments = [segment for segment in path.split("/") if segment]
    return "/" + "/".join(segments[:2]) if segments else "/"


def _record_bearer_audit(request: Request, user_id: str) -> None:
    """Record one auth.bearer_used row per user and User-Agent per hour.

    Only the truncated User-Agent, the route prefix and the user ID are stored; the
    token itself is never written anywhere. A failure here never affects the request.
    """
    if not auth_bearer_audit():
        return
    from app.shared import audit, utc_now
    user_agent = (request.headers.get("user-agent") or "")[:120]
    route = _bearer_route_prefix(request.url.path)
    window_start = (utc_now() - timedelta(hours=1)).isoformat(timespec="seconds")
    try:
        with get_db() as conn:
            duplicate = conn.execute(
                "SELECT 1 FROM audit_log WHERE action='auth.bearer_used' AND user_id=? "
                "AND json_extract(details_json,'$.user_agent')=? AND created_at>=? LIMIT 1",
                (user_id, user_agent, window_start),
            ).fetchone()
            if duplicate:
                return
            audit(
                conn,
                user_id,
                "auth.bearer_used",
                {"user_agent": user_agent, "route": route, "user_id": user_id},
            )
    except Exception as exc:
        logger.warning("bearer audit was skipped (%s)", type(exc).__name__)


def current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict[str, Any]:
    if not credentials or credentials.scheme.lower() not in {"cookie", "bearer"}:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    if credentials.scheme.lower() == "bearer" and not auth_allow_bearer():
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute(
            "SELECT u.id,u.email,u.memory_enabled,u.role,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
            (token_hash,),
        ).fetchone()
    from app.shared import utc_now

    if not row or datetime.fromisoformat(row["expires_at"]) <= utc_now():
        raise HTTPException(status_code=401, detail="세션이 만료됐습니다. 다시 로그인해 주세요.")
    user = dict(row)
    if credentials.scheme.lower() == "bearer":
        _record_bearer_audit(request, user["id"])
    return user


def require_calendar(conn: sqlite3.Connection, user_id: str, provider: str = "demo-calendar") -> None:
    if provider == "local":
        # morrow's own calendar belongs to the user; nothing has to be connected (D12).
        return
    if provider == "google-calendar":
        row = conn.execute("SELECT 1 FROM google_tokens WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=403, detail="Google Calendar를 먼저 연결해 주세요.")
        return
    row = conn.execute("SELECT connected FROM integrations WHERE user_id=? AND provider='demo-calendar'", (user_id,)).fetchone()
    if not row or not row["connected"]:
        raise HTTPException(status_code=403, detail="데모 캘린더를 먼저 연결해 주세요.")


def owned_conversation(conn: sqlite3.Connection, conversation_id: str, user_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation_id, user_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    return row
