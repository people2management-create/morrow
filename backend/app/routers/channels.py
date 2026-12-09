from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from app import config
from app.channels.service import (
    create_pairing_code,
    delete_channel_link,
    list_channel_links,
    process_update,
)
from app.channels.telegram import TelegramAPIError, TelegramAdapter
from app.deps import current_user

router = APIRouter()
logger = logging.getLogger("morrow.channels.router")


def _require_enabled() -> None:
    if not config.channels_enabled():
        raise HTTPException(status_code=404, detail="메신저 채널을 사용할 수 없습니다.")


def _require_bot() -> str:
    token = config.telegram_bot_token()
    if not token:
        raise HTTPException(status_code=503, detail="텔레그램 봇이 설정되지 않았습니다.")
    return token


@router.get("/api/channels/status")
def channels_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _require_enabled()
    return {
        "enabled": True,
        "mode": config.telegram_mode(),
        "bot_configured": bool(config.telegram_bot_token()),
        "webhook_configured": bool(config.telegram_webhook_secret()),
        "links": list_channel_links(str(user["id"])),
    }


@router.post("/api/channels/pairing")
def issue_pairing_code(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _require_enabled()
    _require_bot()
    return create_pairing_code(str(user["id"]))


@router.delete("/api/channels/links/{link_id}", status_code=204)
def remove_channel_link(link_id: str, user: dict[str, Any] = Depends(current_user)) -> Response:
    _require_enabled()
    if not delete_channel_link(str(user["id"]), link_id):
        raise HTTPException(status_code=404, detail="연결을 찾을 수 없습니다.")
    return Response(status_code=204)


@router.post("/api/channels/telegram/webhook")
def telegram_webhook(
    payload: dict[str, Any],
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    _require_enabled()
    if config.telegram_mode() != "webhook":
        raise HTTPException(status_code=404, detail="웹훅 모드가 아닙니다.")
    expected = config.telegram_webhook_secret()
    if not expected:
        raise HTTPException(status_code=503, detail="웹훅 보안 설정이 필요합니다.")
    if not x_telegram_bot_api_secret_token or not secrets.compare_digest(
        expected.encode("utf-8"), x_telegram_bot_api_secret_token.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="웹훅 인증에 실패했습니다.")
    token = _require_bot()
    adapter = TelegramAdapter(token)
    try:
        process_update(adapter, payload)
    except TelegramAPIError:
        logger.warning("Telegram webhook delivery failed")
        raise HTTPException(status_code=503, detail="텔레그램 업데이트를 처리하지 못했습니다.") from None
    finally:
        adapter.close()
    return {"ok": True}
