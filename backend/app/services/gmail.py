"""Read-only Gmail access for the D8 tools.

Only two operations exist: search and reading one message. There is
deliberately no send, modify, delete, trash, draft or label function, and the
only OAuth scope this module accepts is
``https://www.googleapis.com/auth/gmail.readonly``. ``GMAIL_TRANSPORT`` is a
test seam: production leaves it ``None`` and the default network transport is
used, while tests swap in an ``httpx.MockTransport`` (the real Google API is
never called from tests).

Mail text is external content. Every string this module returns is handed to
the model inside an ``<untrusted>`` block by :mod:`app.tools.gmail_tools` and
:mod:`app.services.untrusted`; nothing here executes or follows instructions
found in a message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import re
import threading
import time
from collections import deque
from datetime import timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app import config
from app.database import get_db
from app.services.google_oauth import (
    decrypt_google_tokens,
    google_gmail_scope_granted,
    google_tokens_for_user,
)

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
# Tests replace this with an ``httpx.MockTransport``; production uses the network.
GMAIL_TRANSPORT: httpx.BaseTransport | None = None

RECONNECT_MESSAGE = "Gmail 읽기 권한이 없습니다. 설정 › 연동에서 다시 연결하세요."
RATE_LIMIT_PER_MINUTE = 30
SNIPPET_CHARS = 160
SUBJECT_CHARS = 300

_rate_lock = threading.Lock()
_rate_calls: dict[str, deque[float]] = {}
_clock = time.monotonic

_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_BLOCK_TAGS = {
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "footer",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol",
    "p", "pre", "section", "table", "td", "th", "tr", "ul",
}
_SKIP_TAGS = {"script", "style", "head", "title"}


class GmailError(Exception):
    """A structured, user-safe Gmail failure; never carries mail content."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_content(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def reset_rate_limit_state() -> None:
    """Forget in-process per-user call counts (used by tests)."""
    with _rate_lock:
        _rate_calls.clear()


def check_rate_limit(user_id: str) -> None:
    """Allow at most ``RATE_LIMIT_PER_MINUTE`` Gmail tool calls per user per minute."""
    now = _clock()
    with _rate_lock:
        calls = _rate_calls.setdefault(str(user_id), deque())
        cutoff = now - 60.0
        while calls and calls[0] < cutoff:
            calls.popleft()
        if len(calls) >= RATE_LIMIT_PER_MINUTE:
            raise GmailError(
                "rate_limited",
                "Gmail 요청이 너무 많습니다(분당 30회). 잠시 후 다시 시도해 주세요.",
                429,
            )
        calls.append(now)


def effective_max_results(requested: int | None = None) -> int:
    """The tool may ask for at most ten; the env setting is the default and ceiling."""
    ceiling = config.gmail_max_results()
    value = 10 if requested is None else int(requested)
    return max(1, min(value, ceiling, 10))


def message_id_hash(message_id: str) -> str:
    """Stable, content-free identifier for audit records."""
    return hashlib.sha256(str(message_id).encode("utf-8")).hexdigest()


# --- credentials -------------------------------------------------------------


def _stored_grant(user_id: str) -> tuple[dict[str, Any] | None, str | None]:
    with get_db() as conn:
        token_row = conn.execute(
            "SELECT token_blob FROM google_tokens WHERE user_id=?", (user_id,)
        ).fetchone()
        integration = conn.execute(
            "SELECT scopes_json FROM integrations WHERE user_id=? AND provider='google-calendar'",
            (user_id,),
        ).fetchone()
    if not token_row:
        return None, None
    try:
        tokens = decrypt_google_tokens(token_row["token_blob"])
    except HTTPException as exc:
        raise GmailError(
            "token_unreadable",
            "저장된 Google 토큰을 읽지 못했습니다. 설정 › 연동에서 다시 연결하세요.",
            exc.status_code,
        ) from exc
    return tokens, (integration["scopes_json"] if integration else None)


def _access_token(user_id: str) -> str:
    tokens, scopes_json = _stored_grant(user_id)
    if tokens is None:
        raise GmailError("not_connected", RECONNECT_MESSAGE, 403)
    if not google_gmail_scope_granted(tokens, scopes_json):
        # A connection made before Gmail was enabled lacks the scope.
        raise GmailError("scope_missing", RECONNECT_MESSAGE, 403)
    try:
        fresh = google_tokens_for_user(user_id)
    except HTTPException as exc:
        if exc.status_code in {401, 403}:
            raise GmailError("auth_expired", RECONNECT_MESSAGE, exc.status_code) from exc
        raise GmailError(
            "auth_unavailable",
            "Google 인증을 갱신하지 못했습니다. 잠시 후 다시 시도해 주세요.",
            exc.status_code,
        ) from exc
    token = str(fresh.get("access_token") or "")
    if not token:
        raise GmailError("auth_expired", RECONNECT_MESSAGE, 401)
    return token


def _error_reason(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    errors = error.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        if isinstance(reason, str):
            return reason
    status = error.get("status")
    return status if isinstance(status, str) else None


def _raise_for_status(response: httpx.Response) -> None:
    status = response.status_code
    if status < 400:
        return
    if status == 401:
        raise GmailError("auth_expired", RECONNECT_MESSAGE, 401)
    if status == 403:
        reason = _error_reason(response)
        if reason in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}:
            raise GmailError(
                "rate_limited",
                "Gmail 요청 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.",
                403,
            )
        if reason in {"insufficientPermissions", "forbidden", "PERMISSION_DENIED"}:
            raise GmailError("permission_denied", RECONNECT_MESSAGE, 403)
        raise GmailError(
            "permission_denied",
            "Gmail 요청이 거부되었습니다. 설정 › 연동에서 다시 연결하세요.",
            403,
        )
    if status == 404:
        raise GmailError("not_found", "메일을 찾지 못했습니다.", 404)
    if status == 429:
        raise GmailError(
            "rate_limited",
            "Gmail 요청 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.",
            429,
        )
    if status >= 500:
        raise GmailError(
            "upstream_error",
            "Gmail 서버가 응답하지 않습니다. 잠시 후 다시 시도해 주세요.",
            status,
        )
    raise GmailError("request_failed", "Gmail 요청을 처리하지 못했습니다.", status)


def _get(user_id: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    token = _access_token(user_id)
    url = f"{GMAIL_API_BASE}/{path.lstrip('/')}"
    try:
        with httpx.Client(timeout=20.0, transport=GMAIL_TRANSPORT) as client:
            response = client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)
    except httpx.HTTPError as exc:
        raise GmailError(
            "network_error",
            "Gmail에 연결하지 못했습니다. 네트워크 상태를 확인해 주세요.",
        ) from exc
    _raise_for_status(response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise GmailError("upstream_error", "Gmail 응답을 읽지 못했습니다.") from exc
    if not isinstance(payload, dict):
        raise GmailError("upstream_error", "Gmail 응답 형식이 올바르지 않습니다.")
    return payload


# --- parsing ----------------------------------------------------------------


def _decode_header(value: str | None) -> str:
    """Decode RFC 2047 headers (e.g. ``=?UTF-8?B?..?=``) without touching the text."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except (LookupError, UnicodeError, ValueError):
        return value.strip()


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    raw = payload.get("headers")
    if not isinstance(raw, list):
        return headers
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        if isinstance(name, str) and isinstance(value, str):
            headers[name.strip().lower()] = value
    return headers


def _iso_date(raw: str) -> str:
    """Normalize ``Date:`` to ISO 8601 when parsable; otherwise keep a plain copy."""
    if not raw:
        return ""
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return _decode_header(raw)[:120]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _b64_text(data: str | None) -> str:
    if not isinstance(data, str) or not data:
        return ""
    raw = data.strip().replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        return base64.b64decode(raw).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


class _HtmlText(HTMLParser):
    """Collect visible text from an HTML body; drop script/style and add breaks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(value: str) -> str:
    """Convert an HTML mail body to readable text without executing anything."""
    if not value:
        return ""
    parser = _HtmlText()
    try:
        parser.feed(value)
        parser.close()
        return _normalize_text(html.unescape(parser.text()))
    except (ValueError, AssertionError):
        # Malformed markup: fall back to a plain tag strip rather than failing the read.
        return _normalize_text(html.unescape(re.sub(r"<[^>]+>", " ", value)))


def _normalize_text(value: str) -> str:
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _walk_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    stack = [payload]
    while stack:
        part = stack.pop(0)
        if not isinstance(part, dict):
            continue
        parts.append(part)
        children = part.get("parts")
        if isinstance(children, list):
            stack.extend(children)
    return parts


def _body_text(payload: dict[str, Any], limit: int) -> tuple[str, bool]:
    plain: list[str] = []
    rich: list[str] = []
    for part in _walk_parts(payload):
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, str) or not data:
            continue
        if mime == "text/plain":
            plain.append(_b64_text(data))
        elif mime == "text/html":
            rich.append(html_to_text(_b64_text(data)))
    candidates = plain if any(chunk.strip() for chunk in plain) else rich
    text = _normalize_text("\n\n".join(chunk for chunk in candidates if chunk.strip()))
    truncated = len(text) > limit
    return (text[:limit] if truncated else text), truncated


def _attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Attachment names and sizes only; the body is never downloaded."""
    found: list[dict[str, Any]] = []
    for part in _walk_parts(payload):
        filename = part.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            continue
        size = 0
        body = part.get("body")
        if isinstance(body, dict):
            raw_size = body.get("size")
            if isinstance(raw_size, int) and raw_size >= 0:
                size = raw_size
        found.append({"name": _decode_header(filename)[:200], "size": size})
    return found


def _search_row(message: dict[str, Any]) -> dict[str, Any]:
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    headers = _headers(payload)
    subject = _decode_header(headers.get("subject"))[:SUBJECT_CHARS]
    sender = _decode_header(headers.get("from"))[:SUBJECT_CHARS]
    snippet = _normalize_text(str(message.get("snippet") or ""))[:SNIPPET_CHARS]
    return {
        "message_id": str(message.get("id") or ""),
        "subject": subject,
        "from": sender,
        "date": _iso_date(headers.get("date", "")),
        "snippet": snippet,
    }


# --- public read-only operations --------------------------------------------


def search_messages(user_id: str, query: str, max_results: int | None = None) -> dict[str, Any]:
    """Search the user's own mailbox; returns headers and a short snippet only."""
    limit = effective_max_results(max_results)
    check_rate_limit(user_id)
    listing = _get(
        user_id,
        "users/me/messages",
        {"q": str(query), "maxResults": limit},
    )
    raw_messages = listing.get("messages")
    ids = [
        str(item.get("id"))
        for item in (raw_messages if isinstance(raw_messages, list) else [])
        if isinstance(item, dict) and item.get("id")
    ][:limit]
    rows: list[dict[str, Any]] = []
    for message_id in ids:
        if not _MESSAGE_ID.fullmatch(message_id):
            continue
        message = _get(
            user_id,
            f"users/me/messages/{quote(message_id, safe='')}",
            {"format": "metadata", "metadataHeaders": ["Subject", "From", "Date"]},
        )
        rows.append(_search_row({**message, "id": message.get("id") or message_id}))
    return {"query": str(query), "count": len(rows), "max_results": limit, "messages": rows}


def read_message(user_id: str, message_id: str) -> dict[str, Any]:
    """Read one message: plain-text body (or de-tagged HTML) and attachment names/sizes."""
    message_id = str(message_id).strip()
    if not _MESSAGE_ID.fullmatch(message_id):
        raise GmailError("invalid_message_id", "메시지 ID 형식이 올바르지 않습니다.")
    check_rate_limit(user_id)
    message = _get(user_id, f"users/me/messages/{quote(message_id, safe='')}", {"format": "full"})
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    headers = _headers(payload)
    limit = config.gmail_max_body_chars()
    body, truncated = _body_text(payload, limit)
    return {
        "message_id": str(message.get("id") or message_id),
        "subject": _decode_header(headers.get("subject"))[:SUBJECT_CHARS],
        "from": _decode_header(headers.get("from"))[:SUBJECT_CHARS],
        "date": _iso_date(headers.get("date", "")),
        "body": body,
        "body_truncated": truncated,
        "body_chars": len(body),
        "attachments": _attachments(payload),
    }
