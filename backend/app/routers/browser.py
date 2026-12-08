"""Browser session API for the app UI.

These routes act for the signed-in user directly (not through an approval): the
user pressing a button in their own app is the consent. Agent-driven actions go
through the approval cards in ``/api/approvals`` instead.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from app import config
from app.services import browser_session
from app.shared import current_user

router = APIRouter()


class OpenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=4, max_length=2048)


def _require_enabled() -> None:
    if not config.browser_enabled():
        raise HTTPException(status_code=404, detail="브라우저 자동화가 꺼져 있습니다.")


def _as_http(exc: browser_session.BrowserError) -> HTTPException:
    if isinstance(exc, browser_session.SessionMissing):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, browser_session.HandoverRequired):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, browser_session.UrlBlocked):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=409, detail=str(exc))


@router.get("/api/browser/status")
def status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {
        "enabled": config.browser_enabled(),
        "driver": config.browser_driver(),
        "vault_configured": config.vault_encryption_key() is not None,
        "max_sessions": config.browser_max_sessions_per_user(),
        "session_ttl_seconds": config.browser_session_ttl_seconds(),
    }


@router.get("/api/browser/sessions")
def sessions(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    _require_enabled()
    return browser_session.SESSIONS.list_sessions(str(user["id"]))


@router.post("/api/browser/sessions")
def open_session(payload: OpenInput, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _require_enabled()
    try:
        return browser_session.SESSIONS.open(str(user["id"]), payload.url)
    except browser_session.BrowserError as exc:
        raise _as_http(exc) from exc


@router.get("/api/browser/sessions/{session_id}")
def get_session(session_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _require_enabled()
    try:
        return browser_session.SESSIONS.get(str(user["id"]), session_id)
    except browser_session.BrowserError as exc:
        raise _as_http(exc) from exc


@router.get("/api/browser/sessions/{session_id}/snapshot")
def snapshot(
    session_id: str,
    max_chars: int | None = None,
    max_elements: int | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _require_enabled()
    try:
        return browser_session.SESSIONS.snapshot(
            str(user["id"]), session_id, max_chars=max_chars, max_elements=max_elements
        )
    except browser_session.BrowserError as exc:
        raise _as_http(exc) from exc


@router.get("/api/browser/sessions/{session_id}/screenshot")
def screenshot(session_id: str, user: dict[str, Any] = Depends(current_user)) -> Response:
    """PNG of the page. Password fields are masked, and a revealed secret field stops it."""
    _require_enabled()
    try:
        capture = browser_session.SESSIONS.screenshot(str(user["id"]), session_id)
    except browser_session.BrowserError as exc:
        raise _as_http(exc) from exc
    return Response(
        content=capture["image"],
        media_type=str(capture["mime"]),
        headers={"Cache-Control": "no-store", "X-Morrow-Password-Masked": "1"},
    )


@router.post("/api/browser/sessions/{session_id}/close")
def close_session(session_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _require_enabled()
    try:
        return browser_session.SESSIONS.close(str(user["id"]), session_id)
    except browser_session.BrowserError as exc:
        raise _as_http(exc) from exc
