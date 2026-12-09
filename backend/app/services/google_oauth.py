from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from app import config
from app.database import get_db


# --- gmail (D8): read-only scope only ---------------------------------------
GOOGLE_CALENDAR_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/calendar.events.owned",)
GOOGLE_GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


def requested_google_scopes() -> list[str]:
    """Scopes asked of Google: calendar always, Gmail read-only only when opted in."""
    scopes = list(GOOGLE_CALENDAR_SCOPES)
    if config.google_scopes_gmail():
        scopes.append(GOOGLE_GMAIL_READONLY_SCOPE)
    return scopes


def granted_google_scopes(tokens: dict[str, Any] | None, scopes_json: str | None) -> set[str]:
    """Scopes a stored grant actually carries.

    The token response ``scope`` field is authoritative when present; the
    ``integrations.scopes_json`` record is the fallback for older or refreshed
    grants that do not repeat it. Unknown means not granted, so a connection
    made before Gmail was enabled has to be reconnected.
    """
    granted: set[str] = set()
    if isinstance(tokens, dict):
        raw = tokens.get("scope")
        if isinstance(raw, str):
            granted.update(part for part in raw.split() if part)
        elif isinstance(raw, (list, tuple)):
            granted.update(str(part) for part in raw if part)
    if scopes_json:
        try:
            recorded = json.loads(scopes_json)
        except (TypeError, ValueError):
            recorded = []
        if isinstance(recorded, list):
            granted.update(str(part) for part in recorded if part)
    return granted


def google_gmail_scope_granted(tokens: dict[str, Any] | None, scopes_json: str | None) -> bool:
    return GOOGLE_GMAIL_READONLY_SCOPE in granted_google_scopes(tokens, scopes_json)


def google_config_missing() -> list[str]:
    return [name for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "GOOGLE_TOKEN_ENCRYPTION_KEY") if not os.getenv(name)]


def google_cipher() -> Fernet:
    key = os.getenv("GOOGLE_TOKEN_ENCRYPTION_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Google 토큰 암호화 설정이 필요합니다: GOOGLE_TOKEN_ENCRYPTION_KEY")
    try:
        return Fernet(key.encode())
    except Exception:
        raise HTTPException(status_code=503, detail="GOOGLE_TOKEN_ENCRYPTION_KEY는 Fernet 키여야 합니다. cryptography.fernet.Fernet.generate_key()로 생성하세요.")


def encrypt_google_tokens(tokens: dict[str, Any]) -> str:
    return google_cipher().encrypt(json.dumps(tokens).encode()).decode()


def decrypt_google_tokens(token_blob: str) -> dict[str, Any]:
    try:
        return json.loads(google_cipher().decrypt(token_blob.encode()))
    except (InvalidToken, ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="저장된 Google 토큰을 복호화할 수 없습니다. 암호화 키 설정이 바뀌지 않았는지 확인하세요.")


def frontend_result_url(status: str) -> str:
    frontend = os.getenv("FRONTEND_URL", "http://localhost:3000")
    parts = urlsplit(frontend)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["google_calendar"] = status
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", urlencode(query), parts.fragment))


def google_tokens_for_user(user_id: str) -> dict[str, Any]:
    from app.shared import iso_now, utc_now

    with get_db() as conn:
        row = conn.execute("SELECT token_blob,expires_at FROM google_tokens WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="Google Calendar를 먼저 연결해 주세요.")
    tokens = decrypt_google_tokens(row["token_blob"])
    expiry = datetime.fromisoformat(row["expires_at"])
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry <= utc_now() + timedelta(seconds=60):
        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            raise HTTPException(status_code=401, detail="Google 인증이 만료됐습니다. 연결을 해제한 뒤 다시 연결해 주세요.")
        try:
            response = httpx.post("https://oauth2.googleapis.com/token", data={
                "client_id": os.getenv("GOOGLE_CLIENT_ID"),
                "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }, timeout=15)
            response.raise_for_status()
            fresh = response.json()
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Google 인증 토큰을 갱신하지 못했습니다. 계정을 다시 연결해 주세요.")
        tokens.update(fresh)
        tokens["refresh_token"] = refresh_token
        expires_at = (utc_now() + timedelta(seconds=int(fresh.get("expires_in", 3600)))).isoformat()
        with get_db() as conn:
            conn.execute("UPDATE google_tokens SET token_blob=?,expires_at=?,updated_at=? WHERE user_id=?", (encrypt_google_tokens(tokens), expires_at, iso_now(), user_id))
    return tokens


def google_calendar_request(user_id: str, method: str, path: str, *, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None) -> httpx.Response:
    from app.shared import utc_now

    tokens = google_tokens_for_user(user_id)
    url = "https://www.googleapis.com/calendar/v3/" + path.lstrip("/")
    response = httpx.request(method, url, headers={"Authorization": f"Bearer {tokens['access_token']}"}, params=params, json=body, timeout=20)
    if response.status_code == 401 and tokens.get("refresh_token"):
        with get_db() as conn:
            conn.execute("UPDATE google_tokens SET expires_at=? WHERE user_id=?", ((utc_now() - timedelta(seconds=1)).isoformat(), user_id))
        fresh = google_tokens_for_user(user_id)
        response = httpx.request(method, url, headers={"Authorization": f"Bearer {fresh['access_token']}"}, params=params, json=body, timeout=20)
    return response
