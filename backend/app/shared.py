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
import search_providers

logger = logging.getLogger("morrow.backend")

def utc_now() -> datetime:
    return datetime.now(timezone.utc)

def iso_now() -> str:
    return utc_now().isoformat(timespec="seconds")

def audit(conn: sqlite3.Connection, user_id: str, action: str, details: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
        (secrets.token_hex(16), user_id, action, json.dumps(details or {}, ensure_ascii=False), iso_now()),
    )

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
    provider: str = Field(default="demo-calendar", pattern="^(demo-calendar|google-calendar|local)$")
    idempotency_key: str | None = Field(default=None, max_length=100)

class CodeInput(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    language: str = Field(default="python", pattern="^(python|javascript|typescript|html|css|sql|bash|go|rust)$")

class ImageInput(BaseModel):
    prompt: str = Field(min_length=3, max_length=2000)
    size: str = Field(default="1024x1024", pattern="^(1024x1024|1536x1024|1024x1536)$")
    model: str | None = Field(default=None, max_length=100)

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

# Compatibility re-exports: keep existing app.shared import paths stable.
from app.deps import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    CookieOrBearerAuth,
    _SAFE_METHODS,
    _bearer_route_prefix,
    _record_bearer_audit,
    _session_token_is_active,
    current_user,
    owned_conversation,
    require_calendar,
    security,
)
from app.services.google_oauth import (
    decrypt_google_tokens,
    encrypt_google_tokens,
    frontend_result_url,
    google_calendar_request,
    google_cipher,
    google_config_missing,
    google_tokens_for_user,
)
from app.services import llm as _llm
from app.services.llm import _FallbackModelRequest, _model_request

def call_model(messages: list[dict[str, Any]], image_paths: list[Path] | None = None) -> str | None:
    return _llm.call_model(
        messages,
        image_paths,
        _configured=model_configured,
        _request_builder=_model_request,
        _timeout_getter=model_timeout,
        _logger=logger,
    )

def stream_model(messages: list[dict[str, Any]], image_paths: list[Path] | None = None):
    yield from _llm.stream_model(
        messages,
        image_paths,
        _configured=model_configured,
        _request_builder=_model_request,
        _timeout_getter=model_timeout,
        _logger=logger,
    )

from app.services.search import is_search_request, search_web
