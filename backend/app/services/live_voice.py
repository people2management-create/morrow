"""LiveKit session issuance and opaque worker-session bookkeeping."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from datetime import timedelta
from typing import Any

from fastapi import HTTPException

from app import config
from app.database import get_db
from app.deps import owned_conversation
from app.shared import utc_now

TOKEN_TTL_SECONDS = 600
API_CLEANUP_TIMEOUT_SECONDS = 5.0
AGENT_NAME = "morrow-live-voice"
logger = logging.getLogger("morrow.live_voice")


def live_voice_ready() -> bool:
    """Both kill switches and every API/worker setting must be present."""
    return bool(
        config.voice_enabled()
        and config.live_voice_enabled()
        and config.livekit_url()
        and config.livekit_api_key()
        and config.livekit_api_secret()
        and config.deepgram_api_key()
        and config.cartesia_api_key()
        and config.cartesia_voice_id()
    )


def participant_token(room_name: str, identity: str) -> str:
    """Mint a room-scoped, microphone-only participant token; never log or persist it."""
    from livekit import api

    grants = api.VideoGrants(
        room_join=True,
        room=room_name,
        can_publish=True,
        can_publish_sources=["microphone"],
        can_subscribe=True,
        can_publish_data=False,
        can_update_own_metadata=False,
        room_create=False,
        room_list=False,
        room_record=False,
        room_admin=False,
        ingress_admin=False,
        agent=False,
        can_manage_agent_session=False,
        can_subscribe_metrics=False,
    )
    return (
        api.AccessToken(config.livekit_api_key(), config.livekit_api_secret())
        .with_identity(identity)
        .with_ttl(timedelta(seconds=TOKEN_TTL_SECONDS))
        .with_grants(grants)
        .to_jwt()
    )


def build_dispatch_metadata(session_id: str) -> str:
    """The worker receives only an opaque session handle, never a user or transcript."""
    return json.dumps({"session_id": session_id}, separators=(",", ":"))


async def dispatch_agent_worker(room_name: str, session_id: str) -> str:
    """Dispatch the separately deployed worker and return its opaque dispatch ID."""
    from livekit import api

    async with api.LiveKitAPI(
        config.livekit_url(), config.livekit_api_key(), config.livekit_api_secret()
    ) as livekit_api:
        dispatch = await livekit_api.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=AGENT_NAME,
                room=room_name,
                metadata=build_dispatch_metadata(session_id),
            )
        )
    dispatch_id = str(getattr(dispatch, "id", "")).strip()
    if not dispatch_id:
        raise RuntimeError("LiveKit dispatch did not return an identifier")
    return dispatch_id


def _close_session(session_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE live_voice_sessions SET status='closed', closed_at=? "
            "WHERE id=? AND status!='closed'",
            (utc_now().isoformat(timespec="seconds"), session_id),
        )


def record_dispatch_id(session_id: str, dispatch_id: str) -> None:
    """Persist only the opaque dispatch handle while its session is still live."""
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE live_voice_sessions SET dispatch_id=? "
            "WHERE id=? AND status IN ('starting','active')",
            (dispatch_id, session_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("LiveKit session ended before dispatch registration")


async def cleanup_live_voice_resources(
    room_name: str,
    dispatch_id: str | None,
    *,
    delete_room: bool = True,
) -> None:
    """Best-effort, idempotent server cleanup; API errors never expose response bodies."""
    from livekit import api

    try:
        async with api.LiveKitAPI(
            config.livekit_url(), config.livekit_api_key(), config.livekit_api_secret()
        ) as livekit_api:
            if dispatch_id:
                try:
                    await asyncio.wait_for(
                        livekit_api.agent_dispatch.delete_dispatch(dispatch_id, room_name),
                        timeout=API_CLEANUP_TIMEOUT_SECONDS,
                    )
                except Exception as exc:
                    logger.info("live voice dispatch cleanup skipped (%s)", type(exc).__name__)
            if delete_room:
                try:
                    await asyncio.wait_for(
                        livekit_api.room.delete_room(api.DeleteRoomRequest(room=room_name)),
                        timeout=API_CLEANUP_TIMEOUT_SECONDS,
                    )
                except Exception as exc:
                    logger.info("live voice room cleanup skipped (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("live voice API cleanup failed (%s)", type(exc).__name__)


async def cleanup_live_voice_session(session_id: str) -> None:
    """Tear down the server-side dispatch and room, then mark the row closed."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT room_name,dispatch_id FROM live_voice_sessions WHERE id=?",
            (session_id,),
        ).fetchone()
    if row:
        try:
            await cleanup_live_voice_resources(
                str(row["room_name"]),
                str(row["dispatch_id"]) if row["dispatch_id"] else None,
                delete_room=True,
            )
        finally:
            _close_session(session_id)


async def create_live_voice_session(user: dict[str, Any], conversation_id: str) -> dict[str, Any]:
    if not live_voice_ready():
        raise HTTPException(status_code=404, detail="실시간 음성 기능을 찾을 수 없습니다.")

    now = utc_now()
    created_at = now.isoformat(timespec="seconds")
    user_id = str(user["id"])

    # A stale starting/active row is cleaned by server API before a new session is
    # admitted. The insert transaction below rechecks the unique per-user limit.
    with get_db() as conn:
        owned_conversation(conn, conversation_id, user_id)
        stale = conn.execute(
            "SELECT id,expires_at FROM live_voice_sessions WHERE user_id=? "
            "AND status IN ('starting','active') ORDER BY created_at LIMIT 1",
            (user_id,),
        ).fetchone()
    if stale:
        if str(stale["expires_at"]) > created_at:
            raise HTTPException(status_code=409, detail="이미 실시간 음성 세션이 진행 중입니다.")
        await cleanup_live_voice_session(str(stale["id"]))

    expires_at = (now + timedelta(seconds=TOKEN_TTL_SECONDS)).isoformat(timespec="seconds")
    session_id = secrets.token_hex(16)
    room_name = f"lv_{secrets.token_hex(18)}"
    participant_identity = f"mic_{secrets.token_hex(18)}"

    try:
        with get_db() as conn:
            owned_conversation(conn, conversation_id, user_id)
            conn.execute("DELETE FROM live_voice_sessions WHERE status='closed'")
            active = conn.execute(
                "SELECT 1 FROM live_voice_sessions WHERE user_id=? "
                "AND status IN ('starting','active') LIMIT 1",
                (user_id,),
            ).fetchone()
            if active:
                raise HTTPException(status_code=409, detail="이미 실시간 음성 세션이 진행 중입니다.")
            conn.execute(
                "INSERT INTO live_voice_sessions "
                "(id,user_id,conversation_id,room_name,participant_identity,status,created_at,expires_at) "
                "VALUES(?,?,?,?,?,'starting',?,?)",
                (
                    session_id,
                    user_id,
                    conversation_id,
                    room_name,
                    participant_identity,
                    created_at,
                    expires_at,
                ),
            )
    except sqlite3.IntegrityError:
        # The partial unique index closes the race between parallel token requests.
        raise HTTPException(status_code=409, detail="이미 실시간 음성 세션이 진행 중입니다.") from None

    try:
        token = participant_token(room_name, participant_identity)
    except Exception as exc:
        _close_session(session_id)
        logger.warning("live voice token creation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="실시간 음성 세션을 준비하지 못했습니다.") from None

    dispatch_id: str | None = None
    try:
        dispatch_id = await dispatch_agent_worker(room_name, session_id)
        record_dispatch_id(session_id, dispatch_id)
    except Exception as exc:
        try:
            await cleanup_live_voice_resources(room_name, dispatch_id, delete_room=True)
        finally:
            _close_session(session_id)
        logger.warning("live voice worker dispatch failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="실시간 음성 워커를 사용할 수 없습니다.") from None

    return {
        "server_url": config.livekit_url(),
        "participant_token": token,
        "expires_in_seconds": TOKEN_TTL_SECONDS,
    }


async def activate_worker_session(session_id: str, room_name: str) -> dict[str, Any] | None:
    """Activate a pending dispatch or clean it up if its token/session already expired."""
    if not live_voice_ready():
        return None
    now = utc_now().isoformat(timespec="seconds")
    with get_db() as conn:
        row = conn.execute(
            "SELECT s.id,s.user_id,s.conversation_id,s.room_name,s.participant_identity,"
            "s.expires_at,s.dispatch_id,u.memory_enabled,u.role "
            "FROM live_voice_sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.id=? AND s.room_name=? AND s.status='starting'",
            (session_id, room_name),
        ).fetchone()
    if not row:
        return None
    if str(row["expires_at"]) <= now:
        await cleanup_live_voice_session(session_id)
        return None
    with get_db() as conn:
        current = conn.execute(
            "SELECT s.id,s.user_id,s.conversation_id,s.room_name,s.participant_identity,"
            "s.expires_at,s.dispatch_id,u.memory_enabled,u.role "
            "FROM live_voice_sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.id=? AND s.room_name=? AND s.status='starting' AND s.expires_at>?",
            (session_id, room_name, now),
        ).fetchone()
        if not current:
            return None
        updated = conn.execute(
            "UPDATE live_voice_sessions SET status='active' WHERE id=? AND status='starting'",
            (session_id,),
        )
        if updated.rowcount != 1:
            return None
    return dict(current)


async def close_worker_session(session_id: str) -> None:
    """Close worker resources without retaining audio, transcripts, tokens, or provider data."""
    try:
        await cleanup_live_voice_session(session_id)
    except Exception as exc:
        _close_session(session_id)
        logger.warning("live voice session cleanup failed (%s)", type(exc).__name__)
