from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from xml.etree import ElementTree

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field

from app.config import *
from app.database import get_db, init_db
from app.services import llm_fallback
from agent_orchestrator import AGENT_CATALOG, run_orchestrator
import search_providers

logger = logging.getLogger("morrow.backend")

SESSION_COOKIE_NAME = "morrow_session"
CSRF_COOKIE_NAME = "morrow_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _session_token_is_active(token: str) -> bool:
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

def utc_now() -> datetime:
    return datetime.now(timezone.utc)

def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds")

class AuthInput(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    invite_code: str | None = Field(default=None, max_length=256)

class ChatInput(BaseModel):
    conversation_id: str | None = None
    content: str = Field(min_length=1, max_length=12000)
    document_ids: list[str] = Field(default_factory=list, max_length=10)

class MemoryInput(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    source: str = Field(default="사용자 직접 추가", max_length=100)

class MemoryUpdate(BaseModel):
    content: str = Field(min_length=1, max_length=2000)

class PreferencesInput(BaseModel):
    memory_enabled: bool

class CalendarProposalInput(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    starts_at: str
    ends_at: str
    notes: str = Field(default="", max_length=2000)
    provider: str = Field(default="demo-calendar", pattern="^(demo-calendar|google-calendar)$")
    idempotency_key: str | None = Field(default=None, max_length=100)

class CodeInput(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    language: str = Field(default="python", pattern="^(python|javascript|typescript|html|css|sql|bash|go|rust)$")

class ImageInput(BaseModel):
    prompt: str = Field(min_length=3, max_length=2000)
    size: str = Field(default="1024x1024", pattern="^(1024x1024|1536x1024|1024x1536)$")
    model: str | None = Field(default=None, max_length=100)

class OrchestratorInput(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    agent_ids: list[str] = Field(default_factory=list, max_length=3)

def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256${salt.hex()}${derived.hex()}"

def password_matches(password: str, encoded: str) -> bool:
    try:
        scheme, salt_hex, digest = encoded.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        calculated = password_hash(password, bytes.fromhex(salt_hex)).split("$")[2]
        return secrets.compare_digest(calculated, digest)
    except (ValueError, TypeError):
        return False

def new_session(conn: sqlite3.Connection, user_id: str) -> str:
    token = secrets.token_urlsafe(36)
    conn.execute(
        "INSERT INTO sessions(token_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
        (hashlib.sha256(token.encode()).hexdigest(), user_id, (utc_now() + timedelta(days=SESSION_DAYS)).isoformat(), iso_now()),
    )
    return token


def session_expiry(conn: sqlite3.Connection, token: str) -> datetime:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    row = conn.execute("SELECT expires_at FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
    if not row:
        raise RuntimeError("created session is missing")
    expires_at = datetime.fromisoformat(row["expires_at"])
    return expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)

def audit(conn: sqlite3.Connection, user_id: str, action: str, details: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
        (secrets.token_hex(16), user_id, action, json.dumps(details or {}, ensure_ascii=False), iso_now()),
    )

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
    if not row or datetime.fromisoformat(row["expires_at"]) <= utc_now():
        raise HTTPException(status_code=401, detail="세션이 만료됐습니다. 다시 로그인해 주세요.")
    user = dict(row)
    if credentials.scheme.lower() == "bearer":
        _record_bearer_audit(request, user["id"])
    return user

def require_calendar(conn: sqlite3.Connection, user_id: str, provider: str = "demo-calendar") -> None:
    if provider == "google-calendar":
        row = conn.execute("SELECT 1 FROM google_tokens WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=403, detail="Google Calendar를 먼저 연결해 주세요.")
        return
    row = conn.execute("SELECT connected FROM integrations WHERE user_id=? AND provider='demo-calendar'", (user_id,)).fetchone()
    if not row or not row["connected"]:
        raise HTTPException(status_code=403, detail="데모 캘린더를 먼저 연결해 주세요.")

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
    tokens = google_tokens_for_user(user_id)
    url = "https://www.googleapis.com/calendar/v3/" + path.lstrip("/")
    response = httpx.request(method, url, headers={"Authorization": f"Bearer {tokens['access_token']}"}, params=params, json=body, timeout=20)
    if response.status_code == 401 and tokens.get("refresh_token"):
        with get_db() as conn:
            conn.execute("UPDATE google_tokens SET expires_at=? WHERE user_id=?", ((utc_now() - timedelta(seconds=1)).isoformat(), user_id))
        fresh = google_tokens_for_user(user_id)
        response = httpx.request(method, url, headers={"Authorization": f"Bearer {fresh['access_token']}"}, params=params, json=body, timeout=20)
    return response

def owned_conversation(conn: sqlite3.Connection, conversation_id: str, user_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation_id, user_id)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    return row

def is_search_request(text: str) -> bool:
    return bool(re.search(r"검색|찾아|최신|출처|자료 조사|뉴스|비교해 ?줘", text, re.I))

def search_web(query: str) -> list[dict[str, str]]:
    return search_providers.search(query)

def call_model(messages: list[dict[str, Any]], image_paths: list[Path] | None = None) -> str | None:
    if not model_configured():
        return None
    endpoint = "(unknown)"
    model = os.getenv("OPENAI_MODEL", "unknown")
    route = None
    route_recorded = False
    started = time.monotonic()
    try:
        request = _model_request(messages, image_paths, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model", "unknown"))
        response = httpx.post(endpoint, headers=headers, json=body, timeout=model_timeout())
        response.raise_for_status()
        llm_fallback.record_result(route)
        route_recorded = True
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        try:
            from app.services.metrics import record_llm_call

            record_llm_call(
                model=str(body.get("model", "unknown")),
                purpose="chat",
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                total_ms=int((time.monotonic() - started) * 1000),
                status="ok",
                prompt=messages,
                completion=content,
            )
        except Exception as metrics_exc:
            logger.warning("model metric dispatch failed (%s)", type(metrics_exc).__name__)
        return content
    except Exception as exc:
        if not route_recorded:
            llm_fallback.record_result(route, error=exc)
        try:
            from app.services.metrics import record_llm_call
            record_llm_call(model=model, purpose="chat",
                            total_ms=int((time.monotonic() - started) * 1000), status="error", error=type(exc).__name__, prompt=messages)
        except Exception:
            pass
        logger.warning("model call failed: %s", type(exc).__name__)
        return None


@dataclass(frozen=True)
class _FallbackModelRequest:
    endpoint: str
    headers: dict[str, str]
    body: dict[str, Any]
    route: llm_fallback.RouteSelection

    def __iter__(self):
        return iter((self.endpoint, self.headers, self.body))


def _model_request(
    messages: list[dict[str, Any]],
    image_paths: list[Path] | None = None,
    stream: bool = False,
    *,
    allow_fallback: bool = False,
) -> tuple[str, dict[str, str], dict[str, Any]] | _FallbackModelRequest:
    api_key = os.getenv("OPENAI_API_KEY")
    base = os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    prepared = list(messages)
    if image_paths:
        content: list[dict[str, Any]] = [{"type": "text", "text": prepared[-1]["content"]}]
        for image_path in image_paths[:4]:
            mime = mimetypes.guess_type(image_path.name)[0] or "image/jpeg"
            encoded = base64.b64encode(image_path.read_bytes()).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
        prepared[-1] = {**prepared[-1], "content": content}
    route = None
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    if allow_fallback:
        try:
            route = llm_fallback.select_route(
                primary_base=base,
                primary_model=model,
                primary_api_key=api_key,
                has_images=bool(image_paths),
            )
        except Exception:
            route = None
        if route is not None:
            base = route.api_base
            model = route.model
            api_key = route.api_key
    endpoint = base.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    body: dict[str, Any] = {"model": model, "messages": prepared, "temperature": 0.4}
    if stream:
        body["stream"] = True
    if route is not None:
        return _FallbackModelRequest(endpoint, headers, body, route)
    return endpoint, headers, body


def stream_model(messages: list[dict[str, Any]], image_paths: list[Path] | None = None):
    if not model_configured():
        raise RuntimeError("model is not configured")
    started = time.monotonic()
    endpoint = "(unknown)"
    model = os.getenv("OPENAI_MODEL", "unknown")
    route = None
    status = "error"
    error_type = None
    request_error: BaseException | None = None
    usage: dict[str, Any] | None = None
    ttft_ms: int | None = None
    completion_parts: list[str] = []
    try:
        request = _model_request(messages, image_paths, stream=True, allow_fallback=True)
        endpoint, headers, body = request
        route = getattr(request, "route", None)
        model = str(body.get("model") or "unknown")
        timeout = httpx.Timeout(connect=10.0, read=model_timeout(), write=30.0, pool=10.0)
        with httpx.stream("POST", endpoint, headers=headers, json=body, timeout=timeout) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    status = "ok"
                    return
                try:
                    payload = json.loads(data)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                chunk_usage = payload.get("usage")
                if isinstance(chunk_usage, dict):
                    usage = chunk_usage
                choices = payload.get("choices") or [{}]
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    continue
                delta_payload = choices[0].get("delta") or {}
                if not isinstance(delta_payload, dict):
                    continue
                delta = delta_payload.get("content")
                if delta:
                    if ttft_ms is None:
                        ttft_ms = max(0, int((time.monotonic() - started) * 1000))
                    completion_parts.append(delta)
                    yield delta
        status = "ok"
    except Exception as exc:
        error_type = type(exc).__name__
        request_error = exc
        raise
    finally:
        outcome_error = request_error
        if status != "ok" and outcome_error is None:
            outcome_error = GeneratorExit()
        llm_fallback.record_result(route, error=outcome_error)
        try:
            from app.services.metrics import record_llm_call

            record_llm_call(
                model=model,
                purpose="chat",
                prompt_tokens=usage.get("prompt_tokens") if usage else None,
                completion_tokens=usage.get("completion_tokens") if usage else None,
                ttft_ms=ttft_ms,
                total_ms=max(0, int((time.monotonic() - started) * 1000)),
                status=status,
                error=error_type,
                prompt=messages,
                completion="".join(completion_parts),
            )
        except Exception as metrics_exc:  # streaming metrics must not break a response
            logger.warning("stream model metric dispatch failed (%s)", type(metrics_exc).__name__)


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}

def extract_query(text: str) -> str:
    cleaned = re.sub(r"^(?:웹(?:에서)?\s*)?(?:검색|찾아|조사|알아봐)\s*(?:해줘|주세요|줘)?[,: ]*", "", text.strip(), flags=re.I)
    return cleaned[:300] or text[:300]

def extract_document(filename: str, data: bytes) -> tuple[str, list[dict[str, Any]]]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            pages = [{"page": idx + 1, "text": (page.extract_text() or "")[:20000]} for idx, page in enumerate(reader.pages)]
            return "\n\n".join(f"[페이지 {p['page']}]\n{p['text']}" for p in pages), pages
        except Exception:
            return "", []
    if suffix == ".docx":
        try:
            with zipfile.ZipFile(BytesIO(data)) as archive:
                root = ElementTree.fromstring(archive.read("word/document.xml"))
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            paragraphs = ["".join(node.itertext()) for node in root.findall(".//w:p", ns)]
            text = "\n".join(p.strip() for p in paragraphs if p.strip())
            return text, [{"page": 1, "text": text}]
        except Exception:
            return "", []
    if suffix in {".txt", ".md", ".csv", ".json", ".html", ".htm", ".xml"}:
        text = data.decode("utf-8", errors="replace")[:100000]
        if suffix in {".html", ".htm", ".xml"}:
            text = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", text, flags=re.I | re.S)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        text = re.sub(r"\s+", " ", text).strip()
        return text, [{"page": 1, "text": text}]
    return "", []

def normalize_datetime(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="날짜와 시간은 ISO 8601 형식이어야 합니다.")
    if dt.tzinfo is None:
        raise HTTPException(status_code=422, detail="시간대 정보가 필요합니다. 예: 2026-12-07T15:00:00+09:00")
    return dt.astimezone(timezone.utc).isoformat(timespec="minutes")
