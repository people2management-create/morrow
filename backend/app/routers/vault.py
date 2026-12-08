"""Secret vault API: metadata in, metadata out. Secrets never leave the server."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services import vault
from app.shared import current_user

def _require_configured() -> None:
    """Without VAULT_ENCRYPTION_KEY the vault does not exist: no metadata, no writes."""
    from app import config

    if config.vault_encryption_key() is None:
        raise HTTPException(status_code=404, detail="비밀 금고가 설정되어 있지 않습니다.")


router = APIRouter(dependencies=[Depends(_require_configured)])


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str = Field(min_length=1, max_length=400, description="예: github.com 또는 https://github.com/login")
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=512)
    totp_secret: str | None = Field(default=None, max_length=256, description="선택: Base32 TOTP 시크릿")
    label: str = Field(default="", max_length=100)


class LoginUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str | None = Field(default=None, min_length=1, max_length=512)
    totp_secret: str | None = Field(default=None, max_length=256, description="빈 문자열이면 TOTP를 제거합니다.")
    label: str | None = Field(default=None, max_length=100)


class CardInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: str = Field(min_length=12, max_length=32)
    cvc: str = Field(min_length=3, max_length=4)
    expiry_month: int = Field(ge=1, le=12)
    expiry_year: int = Field(ge=2000, le=2100)
    label: str = Field(default="", max_length=100)
    cardholder: str = Field(default="", max_length=100)


@router.get("/api/vault/status")
def status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return vault.vault_status(str(user["id"]))


@router.get("/api/vault/logins")
def logins(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return vault.list_logins(str(user["id"]))


@router.post("/api/vault/logins")
def add_login(payload: LoginInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return vault.add_login(
        str(user["id"]),
        site=payload.site,
        username=payload.username,
        password=payload.password,
        totp_secret=payload.totp_secret,
        label=payload.label,
    )


@router.patch("/api/vault/logins/{login_id}")
def update_login(login_id: str, payload: LoginUpdate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return vault.update_login(
        str(user["id"]),
        login_id,
        password=payload.password,
        totp_secret=payload.totp_secret,
        label=payload.label,
    )


@router.delete("/api/vault/logins/{login_id}")
def delete_login(login_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    vault.delete_login(str(user["id"]), login_id)
    return {"status": "deleted"}


@router.get("/api/vault/cards")
def cards(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    return vault.list_cards(str(user["id"]))


@router.post("/api/vault/cards")
def add_card(payload: CardInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return vault.add_card(
        str(user["id"]),
        number=payload.number,
        cvc=payload.cvc,
        expiry_month=payload.expiry_month,
        expiry_year=payload.expiry_year,
        label=payload.label,
        cardholder=payload.cardholder,
    )


@router.delete("/api/vault/cards/{card_id}")
def delete_card(card_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    vault.delete_card(str(user["id"]), card_id)
    return {"status": "deleted"}
