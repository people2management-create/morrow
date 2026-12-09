from __future__ import annotations

import logging
import re
import threading
import traceback
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app import config
from app.channels.base import ChannelMessage

logger = logging.getLogger("morrow.channels.telegram")
_TOKEN_PATH = re.compile(r"(/bot)[^/\s?#]+(?=/|$)")
_PRIVATE_ID = re.compile(r"^[0-9]{1,20}$")
_REDACTION_LOGGERS = (
    "httpx",
    "httpx._client",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.proxy",
)
_REDACTION_LOCK = threading.Lock()


def _redact_text(value: str) -> str:
    return _TOKEN_PATH.sub(r"\1[REDACTED]", value)


def _redact_http_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, bytes):
        return _redact_text(value.decode("utf-8", errors="replace"))
    if isinstance(value, httpx.URL):
        return _redact_text(str(value))
    if isinstance(value, httpx.Request):
        return f"{value.method} {_redact_text(str(value.url))}"
    if isinstance(value, tuple):
        return tuple(_redact_http_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_http_value(item) for item in value]
    if isinstance(value, dict):
        return {
            _redact_http_value(key): _redact_http_value(item)
            for key, item in value.items()
        }
    return value


class _TelegramTokenRedactionFilter(logging.Filter):
    """Redact Telegram bot-token URL path segments from HTTP client logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_http_value(record.msg)
        record.args = _redact_http_value(record.args)
        if record.exc_info:
            rendered = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = _redact_text(rendered)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        return True


def _install_token_redaction() -> None:
    with _REDACTION_LOCK:
        for name in _REDACTION_LOGGERS:
            target = logging.getLogger(name)
            if not any(isinstance(item, _TelegramTokenRedactionFilter) for item in target.filters):
                target.addFilter(_TelegramTokenRedactionFilter())


def _safe_app_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        path = parsed.path.rstrip("/")
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    except ValueError:
        return None


def _private_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _PRIVATE_ID.fullmatch(candidate) else None


class TelegramAPIError(RuntimeError):
    """A provider failure with no token, URL, body, or chat data in its message."""


class TelegramAdapter:
    """Small Telegram Bot API adapter; credentials are read only from process config."""

    def __init__(
        self,
        token: str | None = None,
        *,
        client: httpx.Client | None = None,
        app_public_url: str | None = None,
        timeout_seconds: float = 40.0,
    ) -> None:
        resolved_token = token if token is not None else config.telegram_bot_token()
        if not resolved_token:
            raise ValueError("텔레그램 봇 토큰이 설정되지 않았습니다.")
        _install_token_redaction()
        self._token = resolved_token.strip()
        self._client = client or httpx.Client(timeout=timeout_seconds)
        self._owns_client = client is None
        self._timeout_seconds = timeout_seconds
        configured_url = app_public_url if app_public_url is not None else config.app_public_url()
        self._approval_link = _safe_app_url(configured_url)

    @property
    def approval_link(self) -> str | None:
        return self._approval_link

    def parse_update(self, update: dict[str, Any]) -> ChannelMessage | None:
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or chat.get("type") != "private" or not isinstance(sender, dict):
            return None
        chat_id = _private_id(chat.get("id"))
        sender_id = _private_id(sender.get("id"))
        text = message.get("text")
        if not chat_id or not sender_id or chat_id != sender_id:
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        update_id = update.get("update_id")
        if isinstance(update_id, bool) or not isinstance(update_id, int):
            update_id = None
        return ChannelMessage(chat_id=chat_id, sender_id=sender_id, text=text, update_id=update_id)

    def _call(self, method: str, payload: dict[str, Any]) -> Any:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            response = self._client.post(url, json=payload, timeout=self._timeout_seconds)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            logger.warning("Telegram API request failed (%s)", type(exc).__name__)
            raise TelegramAPIError("텔레그램 API 요청에 실패했습니다.") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            logger.warning("Telegram API returned an unsuccessful response")
            raise TelegramAPIError("텔레그램 API 요청에 실패했습니다.")
        return data.get("result")

    def send_message(self, chat_id: str, text: str) -> None:
        safe_chat_id = _private_id(chat_id)
        if not safe_chat_id:
            raise TelegramAPIError("텔레그램 메시지를 보낼 수 없습니다.")
        message = text.strip() or "응답을 준비하지 못했습니다. 웹 앱에서 다시 시도해 주세요."
        if len(message) > 4096:
            message = message[:4095] + "…"
        self._call("sendMessage", {"chat_id": safe_chat_id, "text": message})

    def get_updates(self, *, offset: int | None, timeout_seconds: int = 30) -> list[dict[str, Any]]:
        timeout = min(50, max(1, int(timeout_seconds)))
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = int(offset)
        result = self._call("getUpdates", payload)
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
