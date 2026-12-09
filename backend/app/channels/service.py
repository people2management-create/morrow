from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from typing import Any

from app import config
from app.channels.base import ChannelAdapter
from app.database import get_db
from app.shared import ChatInput, audit, iso_now, utc_now

logger = logging.getLogger("morrow.channels")
_PAIR_COMMAND = re.compile(r"^/pair(?:@[A-Za-z0-9_]+)?\s+([A-Za-z0-9_-]{20,128})\s*$", re.IGNORECASE)
_PAIR_CODE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_RATE_WINDOW_SECONDS = 60.0
_rate_hits: dict[str, deque[float]] = {}
_rate_lock = threading.Lock()


def create_pairing_code(user_id: str) -> dict[str, Any]:
    code = secrets.token_urlsafe(24)
    now = utc_now()
    expires_at = now + timedelta(seconds=config.channel_pairing_code_ttl_seconds())
    with get_db() as conn:
        conn.execute("DELETE FROM channel_pairing_codes WHERE user_id=?", (user_id,))
        conn.execute(
            "INSERT INTO channel_pairing_codes(id,user_id,code_hash,expires_at,created_at) VALUES(?,?,?,?,?)",
            (
                secrets.token_hex(16),
                user_id,
                hashlib.sha256(code.encode("utf-8")).hexdigest(),
                expires_at.isoformat(timespec="seconds"),
                now.isoformat(timespec="seconds"),
            ),
        )
        audit(
            conn,
            user_id,
            "channel.pairing_code_created",
            {"provider": "telegram", "ttl_seconds": config.channel_pairing_code_ttl_seconds()},
        )
    return {
        "code": code,
        "expires_at": expires_at.isoformat(timespec="seconds"),
        "expires_in_seconds": config.channel_pairing_code_ttl_seconds(),
    }


def list_channel_links(user_id: str) -> list[dict[str, str]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,created_at FROM channel_links WHERE user_id=? ORDER BY created_at DESC,id",
            (user_id,),
        ).fetchall()
    return [{"id": str(row["id"]), "created_at": str(row["created_at"])} for row in rows]


def delete_channel_link(user_id: str, link_id: str) -> bool:
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM channel_links WHERE id=? AND user_id=?", (link_id, user_id))
        if cursor.rowcount:
            audit(conn, user_id, "channel.link_removed", {"provider": "telegram"})
            return True
    return False


def complete_pairing(code: str, chat_id: str) -> str:
    if not _PAIR_CODE.fullmatch(code):
        return "invalid"
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    now = utc_now().isoformat(timespec="seconds")
    conversation_id = secrets.token_hex(16)
    link_id = secrets.token_hex(16)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM channel_pairing_codes WHERE expires_at<=?", (now,))
        pairing = conn.execute(
            "SELECT user_id FROM channel_pairing_codes WHERE code_hash=? AND expires_at>?",
            (code_hash, now),
        ).fetchone()
        if not pairing:
            return "invalid"
        user_id = str(pairing["user_id"])
        conn.execute("DELETE FROM channel_pairing_codes WHERE code_hash=?", (code_hash,))
        existing = conn.execute(
            "SELECT 1 FROM channel_links WHERE telegram_chat_id=?", (chat_id,)
        ).fetchone()
        if existing:
            return "already_linked"
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            (conversation_id, user_id, "텔레그램 대화", now, now),
        )
        conn.execute(
            "INSERT INTO channel_links(id,user_id,telegram_chat_id,conversation_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (link_id, user_id, chat_id, conversation_id, now, now),
        )
        audit(conn, user_id, "channel.link_created", {"provider": "telegram"})
    return "linked"


def allow_user_message(user_id: str, *, now: float | None = None) -> bool:
    timestamp = time.monotonic() if now is None else now
    limit = config.channel_rate_limit_per_minute()
    cutoff = timestamp - _RATE_WINDOW_SECONDS
    with _rate_lock:
        for key, entries in list(_rate_hits.items()):
            while entries and entries[0] <= cutoff:
                entries.popleft()
            if not entries:
                _rate_hits.pop(key, None)
        entries = _rate_hits.setdefault(user_id, deque())
        while entries and entries[0] <= cutoff:
            entries.popleft()
        if len(entries) >= limit:
            return False
        entries.append(timestamp)
        return True


def _link_for_chat(chat_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id,user_id,conversation_id FROM channel_links WHERE telegram_chat_id=?",
            (chat_id,),
        ).fetchone()
    return dict(row) if row else None


def _ensure_conversation(link: dict[str, Any]) -> str | None:
    if link.get("conversation_id"):
        return str(link["conversation_id"])
    now = iso_now()
    conversation_id = secrets.token_hex(16)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT conversation_id,user_id FROM channel_links WHERE id=?", (link["id"],)
        ).fetchone()
        if not current:
            return None
        if current["conversation_id"]:
            return str(current["conversation_id"])
        conn.execute(
            "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            (conversation_id, current["user_id"], "텔레그램 대화", now, now),
        )
        conn.execute(
            "UPDATE channel_links SET conversation_id=?,updated_at=? WHERE id=?",
            (conversation_id, now, link["id"]),
        )
    return conversation_id


def _user_for_link(user_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id,email,memory_enabled,role FROM users WHERE id=?", (user_id,)
        ).fetchone()
    return dict(row) if row else None


def _approval_is_pending(message: dict[str, Any]) -> bool:
    events = message.get("tool_events")
    if not isinstance(events, list):
        return False
    for event in events:
        if not isinstance(event, dict):
            continue
        approval = event.get("approval")
        if event.get("status") == "approval_pending":
            return True
        if isinstance(approval, dict) and approval.get("status") == "pending":
            return True
    return False


def _approval_message(adapter: ChannelAdapter) -> str:
    if adapter.approval_link:
        return f"승인이 필요한 작업이 대기 중입니다. 웹 앱에서 내용을 확인해 주세요.\n{adapter.approval_link}"
    return "승인이 필요한 작업이 대기 중입니다. 웹 앱 주소가 설정되지 않아 링크를 보낼 수 없습니다."


def process_update(adapter: ChannelAdapter, update: dict[str, Any]) -> None:
    """Handle one provider update without exposing provider identifiers or message content in logs."""
    if not config.channels_enabled():
        return
    message = adapter.parse_update(update)
    if message is None:
        return

    pair_match = _PAIR_COMMAND.fullmatch(message.text.strip())
    if pair_match:
        result = complete_pairing(pair_match.group(1), message.chat_id)
        if result == "linked":
            reply = "텔레그램이 웹 앱과 연결되었습니다."
        elif result == "already_linked":
            reply = "이미 연결된 채팅입니다. 웹 앱의 연결 목록을 확인해 주세요."
        else:
            reply = "코드가 유효하지 않거나 만료되었습니다. 웹 앱에서 새 코드를 발급해 주세요."
        adapter.send_message(message.chat_id, reply)
        return

    link = _link_for_chat(message.chat_id)
    if not link:
        logger.debug("ignored unpaired Telegram sender")
        return
    user_id = str(link["user_id"])
    if not allow_user_message(user_id):
        adapter.send_message(message.chat_id, "메시지 요청 한도에 도달했습니다. 잠시 후 다시 시도해 주세요.")
        return
    conversation_id = _ensure_conversation(link)
    user = _user_for_link(user_id)
    if not conversation_id or not user:
        logger.warning("Telegram link could not be resolved")
        return

    try:
        from app.routers import chat as chat_router

        result = chat_router.send_chat(
            ChatInput(conversation_id=conversation_id, content=message.text, document_ids=[]),
            user,
        )
    except Exception as exc:
        logger.warning("Telegram chat processing failed (%s)", type(exc).__name__)
        adapter.send_message(message.chat_id, "응답을 처리하지 못했습니다. 웹 앱에서 다시 시도해 주세요.")
        return

    response_message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(response_message, dict):
        adapter.send_message(message.chat_id, "응답을 가져오지 못했습니다. 웹 앱에서 다시 시도해 주세요.")
        return
    if _approval_is_pending(response_message):
        adapter.send_message(message.chat_id, _approval_message(adapter))
        return
    answer = response_message.get("content")
    if not isinstance(answer, str) or not answer.strip():
        answer = "응답을 준비하지 못했습니다. 웹 앱에서 다시 시도해 주세요."
    adapter.send_message(message.chat_id, answer[:4095] + "…" if len(answer) > 4096 else answer)
