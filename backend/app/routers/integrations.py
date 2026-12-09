from __future__ import annotations

import base64
import hashlib
import httpx
import json
import os
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse

from app import config
from app.database import get_db
from app.deps import current_user
from app.services.google_oauth import (
    GOOGLE_CALENDAR_SCOPES,
    GOOGLE_GMAIL_READONLY_SCOPE,
    decrypt_google_tokens,
    encrypt_google_tokens,
    frontend_result_url,
    google_cipher,
    google_config_missing,
    granted_google_scopes,
    requested_google_scopes,
)
from app.shared import audit, iso_now, utc_now

router = APIRouter()

@router.get("/api/integrations")
def list_integrations(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT updated_at FROM google_tokens WHERE user_id=?", (user["id"],)).fetchone()
        demo = conn.execute("SELECT connected,updated_at FROM integrations WHERE user_id=? AND provider='demo-calendar'", (user["id"],)).fetchone()
    configured = not google_config_missing()
    google_connected = bool(row) and configured
    scopes = list(GOOGLE_CALENDAR_SCOPES)
    if config.google_scopes_gmail():
        scopes.append(GOOGLE_GMAIL_READONLY_SCOPE)
    return [
        {"provider": "google-calendar", "name": "Google Calendar", "connected": google_connected, "configured": configured, "scopes": scopes, "is_demo": False, "updated_at": row["updated_at"] if row else None, "notice": "연결되면 기본 캘린더의 일정을 읽고, 승인한 일정만 생성합니다." if configured else "Google Cloud OAuth와 토큰 암호화 설정이 필요합니다."},
        {"provider": "demo-calendar", "name": "로컬 데모 캘린더", "connected": bool(demo["connected"]) if demo else False, "configured": True, "scopes": ["일정 읽기", "일정 생성"], "is_demo": True, "updated_at": demo["updated_at"] if demo else None, "notice": "외부 캘린더와 동기화되지 않는 로컬 데모 저장소입니다."},
    ]


@router.post("/api/integrations/google-calendar/connect")
def connect_google_calendar(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    missing = google_config_missing()
    if missing:
        raise HTTPException(status_code=503, detail="Google Calendar OAuth 설정이 필요합니다: " + ", ".join(missing))
    google_cipher()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with get_db() as conn:
        conn.execute("DELETE FROM google_oauth_states WHERE expires_at<?", (iso_now(),))
        conn.execute("INSERT INTO google_oauth_states(state_hash,user_id,code_verifier,expires_at,created_at) VALUES(?,?,?,?,?)", (hashlib.sha256(state.encode()).hexdigest(), user["id"], verifier, (utc_now() + timedelta(minutes=10)).isoformat(), iso_now()))
    query = urlencode({
        "client_id": os.getenv("GOOGLE_CLIENT_ID"),
        "redirect_uri": os.getenv("GOOGLE_REDIRECT_URI"),
        "response_type": "code",
        "scope": " ".join(requested_google_scopes()),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return {"authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + query, "expires_in": 600}


@router.get("/api/integrations/google-calendar/callback")
def google_calendar_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> RedirectResponse:
    if not state:
        return RedirectResponse(frontend_result_url("failed"), status_code=303)
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT user_id,code_verifier,expires_at FROM google_oauth_states WHERE state_hash=?", (state_hash,)).fetchone()
        conn.execute("DELETE FROM google_oauth_states WHERE state_hash=?", (state_hash,))
    if not row or datetime.fromisoformat(row["expires_at"]) <= utc_now() or error or not code:
        return RedirectResponse(frontend_result_url("failed"), status_code=303)
    missing = google_config_missing()
    if missing:
        return RedirectResponse(frontend_result_url("setup_required"), status_code=303)
    try:
        response = httpx.post("https://oauth2.googleapis.com/token", data={
            "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "code": code,
            "code_verifier": row["code_verifier"],
            "grant_type": "authorization_code",
            "redirect_uri": os.getenv("GOOGLE_REDIRECT_URI"),
        }, timeout=20)
        response.raise_for_status()
        tokens = response.json()
        if not tokens.get("access_token"):
            raise ValueError("missing access token")
        with get_db() as conn:
            previous = conn.execute("SELECT token_blob FROM google_tokens WHERE user_id=?", (row["user_id"],)).fetchone()
            if not tokens.get("refresh_token") and previous:
                tokens["refresh_token"] = decrypt_google_tokens(previous["token_blob"]).get("refresh_token")
            expires_at = (utc_now() + timedelta(seconds=int(tokens.get("expires_in", 3600)))).isoformat()
            conn.execute("INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET token_blob=excluded.token_blob,expires_at=excluded.expires_at,updated_at=excluded.updated_at", (row["user_id"], encrypt_google_tokens(tokens), expires_at, iso_now()))
            # Record the scopes Google actually granted; requested scopes are the
            # fallback when an older token response does not repeat ``scope``.
            granted = granted_google_scopes(tokens, None) or set(requested_google_scopes())
            conn.execute("INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(user_id,provider) DO UPDATE SET connected=1,scopes_json=excluded.scopes_json,updated_at=excluded.updated_at", (row["user_id"], "google-calendar", 1, json.dumps(sorted(granted)), iso_now()))
            audit(conn, row["user_id"], "integration.connected", {"provider": "google-calendar"})
    except (httpx.HTTPError, ValueError, KeyError, HTTPException):
        return RedirectResponse(frontend_result_url("failed"), status_code=303)
    return RedirectResponse(frontend_result_url("connected"), status_code=303)


@router.delete("/api/integrations/google-calendar")
def disconnect_google_calendar(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT token_blob FROM google_tokens WHERE user_id=?", (user["id"],)).fetchone()
    if row:
        try:
            access_token = decrypt_google_tokens(row["token_blob"]).get("access_token")
            if access_token:
                httpx.post("https://oauth2.googleapis.com/revoke", data={"token": access_token}, timeout=10)
        except (HTTPException, httpx.HTTPError):
            pass
    with get_db() as conn:
        conn.execute("DELETE FROM google_tokens WHERE user_id=?", (user["id"],))
        conn.execute("UPDATE integrations SET connected=0,updated_at=? WHERE user_id=? AND provider='google-calendar'", (iso_now(), user["id"]))
        audit(conn, user["id"], "integration.disconnected", {"provider": "google-calendar"})
    return {"provider": "google-calendar", "connected": False}


@router.post("/api/integrations/demo-calendar/connect")
def connect_demo_calendar(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("UPDATE integrations SET connected=1,updated_at=? WHERE user_id=? AND provider='demo-calendar'", (iso_now(), user["id"]))
        audit(conn, user["id"], "integration.connected", {"provider": "demo-calendar", "scopes": ["일정 읽기", "일정 생성"]})
    return {"provider": "demo-calendar", "connected": True, "is_demo": True}


@router.delete("/api/integrations/demo-calendar")
def disconnect_demo_calendar(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("UPDATE integrations SET connected=0,updated_at=? WHERE user_id=? AND provider='demo-calendar'", (iso_now(), user["id"]))
        audit(conn, user["id"], "integration.disconnected", {"provider": "demo-calendar"})
    return {"provider": "demo-calendar", "connected": False}
