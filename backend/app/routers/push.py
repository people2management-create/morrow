"""Authenticated browser subscription endpoints for Web Push."""

from __future__ import annotations

import base64
import ipaddress
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.database import get_db
from app.services import push as push_service
from app.shared import audit, current_user

router = APIRouter(prefix="/api/push", tags=["push"])


class SubscriptionKeys(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)

    @field_validator("p256dh")
    @classmethod
    def validate_p256dh(cls, value: str) -> str:
        try:
            decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        except Exception as exc:
            raise ValueError("유효한 푸시 공개키가 필요합니다.") from exc
        if len(decoded) != 65 or decoded[0] != 4:
            raise ValueError("유효한 푸시 공개키가 필요합니다.")
        return value

    @field_validator("auth")
    @classmethod
    def validate_auth(cls, value: str) -> str:
        try:
            decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        except Exception as exc:
            raise ValueError("유효한 푸시 인증 키가 필요합니다.") from exc
        if len(decoded) != 16:
            raise ValueError("유효한 푸시 인증 키가 필요합니다.")
        return value


class SubscribeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1, max_length=2048)
    keys: SubscriptionKeys

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        try:
            parts = urlsplit(value)
            host = parts.hostname
            _ = parts.port
        except ValueError as exc:
            raise ValueError("HTTPS 푸시 주소가 필요합니다.") from exc
        if (
            parts.scheme.lower() != "https"
            or not host
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ValueError("HTTPS 푸시 주소가 필요합니다.")
        normalized_host = host.rstrip(".").lower()
        if normalized_host in {"localhost", "localhost.localdomain"} or normalized_host.endswith(
            (".localhost", ".local", ".internal")
        ):
            raise ValueError("공개 HTTPS 푸시 주소가 필요합니다.")
        try:
            address = ipaddress.ip_address(normalized_host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError("공개 HTTPS 푸시 주소가 필요합니다.")
        return value


class UnsubscribeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1, max_length=2048)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return SubscribeInput.validate_endpoint(value)


@router.get("/config")
def get_push_config() -> dict:
    return push_service.public_config()


@router.post("/subscribe")
def subscribe(
    payload: SubscribeInput,
    request: Request,
    user: dict = Depends(current_user),
) -> dict[str, bool]:
    with get_db() as conn:
        push_service.save_subscription(
            conn,
            user_id=str(user["id"]),
            endpoint=payload.endpoint,
            keys=payload.keys.model_dump(),
            user_agent=request.headers.get("user-agent"),
        )
    return {"ok": True}


@router.delete("/subscribe")
def unsubscribe(
    payload: UnsubscribeInput,
    user: dict = Depends(current_user),
) -> dict[str, bool]:
    with get_db() as conn:
        push_service.delete_subscription(conn, user_id=str(user["id"]), endpoint=payload.endpoint)
    return {"ok": True}


@router.post("/test")
def send_test_push(user: dict = Depends(current_user)) -> dict[str, object]:
    """Send a title-only test push to the signed-in user's own subscriptions."""
    user_id = str(user["id"])
    with get_db() as conn:
        sent, failed = push_service.send_test_notification(conn, user_id)
        audit(conn, user_id, "push.test", {"sent": sent, "failed": failed})
    if failed and not sent:
        raise HTTPException(
            status_code=502,
            detail="시험 알림을 보내지 못했습니다. 이 기기에서 알림을 다시 켜 주세요.",
        )
    return {"ok": True, "sent": sent, "failed": failed}
