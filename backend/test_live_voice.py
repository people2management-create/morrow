from __future__ import annotations

import asyncio
import re

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import live_voice as live_voice_service

API_KEY = "synthetic-livekit-key"
API_SECRET = "synthetic-livekit-secret-with-more-than-32-bytes"


@pytest.fixture

def live_voice_context(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "live-voice.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    for name, value in {
        "VOICE_ENABLED": "1",
        "LIVE_VOICE_ENABLED": "1",
        "LIVEKIT_URL": "wss://livekit.example.test",
        "LIVEKIT_API_KEY": API_KEY,
        "LIVEKIT_API_SECRET": API_SECRET,
        "DEEPGRAM_API_KEY": "synthetic-deepgram-key",
        "CARTESIA_API_KEY": "synthetic-cartesia-key",
        "CARTESIA_VOICE_ID": "synthetic-voice-id",
    }.items():
        monkeypatch.setenv(name, value)
    init_db()
    client = TestClient(api.app)
    signup = client.post(
        "/api/auth/signup",
        json={"email": "voice-owner@example.com", "password": "correct-horse-42"},
    )
    assert signup.status_code == 200
    bearer = {"Authorization": f"Bearer {signup.json()['token']}"}
    conversation = client.post("/api/conversations", headers=bearer)
    assert conversation.status_code == 200
    return {
        "client": client,
        "bearer": bearer,
        "conversation_id": conversation.json()["id"],
    }


def _csrf(context) -> dict[str, str]:
    return {"X-CSRF-Token": context["client"].cookies.get("morrow_csrf", "")}


def _ready_client(context, monkeypatch, *, dispatch=None):
    async def default_dispatch(_room_name: str, _session_id: str) -> str:
        return "synthetic-dispatch-id"

    monkeypatch.setattr(
        live_voice_service,
        "dispatch_agent_worker",
        dispatch or default_dispatch,
    )
    return context["client"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("VOICE_ENABLED", "0"),
        ("LIVE_VOICE_ENABLED", "0"),
        ("LIVEKIT_URL", "https://livekit.example.test"),
        ("LIVEKIT_API_KEY", ""),
        ("LIVEKIT_API_SECRET", ""),
        ("DEEPGRAM_API_KEY", ""),
        ("CARTESIA_API_KEY", ""),
        ("CARTESIA_VOICE_ID", ""),
    ],
)
def test_token_route_is_hidden_when_either_gate_or_required_setting_is_missing(
    live_voice_context, monkeypatch, name, value
):
    monkeypatch.setenv(name, value)
    response = live_voice_context["client"].post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )
    assert response.status_code == 404
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM live_voice_sessions").fetchone()[0] == 0


def test_token_requires_cookie_csrf_and_only_accepts_conversation_id(live_voice_context, monkeypatch):
    _ready_client(live_voice_context, monkeypatch)
    client = live_voice_context["client"]
    conversation_id = live_voice_context["conversation_id"]

    assert client.post("/api/voice/token", json={"conversation_id": conversation_id}).status_code == 403
    assert client.post(
        "/api/voice/token",
        headers={"X-CSRF-Token": "wrong"},
        json={"conversation_id": conversation_id},
    ).status_code == 403

    unauthenticated = TestClient(api.app)
    assert unauthenticated.post(
        "/api/voice/token",
        headers=live_voice_context["bearer"],
        json={"conversation_id": conversation_id},
    ).status_code == 401

    extra = client.post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": conversation_id, "room_name": "client-chosen"},
    )
    assert extra.status_code == 422


def test_token_checks_conversation_ownership(live_voice_context, monkeypatch):
    client = _ready_client(live_voice_context, monkeypatch)
    other_signup = client.post(
        "/api/auth/signup",
        json={"email": "voice-other@example.com", "password": "correct-horse-42"},
    )
    assert other_signup.status_code == 200
    other_bearer = {"Authorization": f"Bearer {other_signup.json()['token']}"}
    other_conversation = client.post("/api/conversations", headers=other_bearer)
    assert other_conversation.status_code == 200

    response = client.post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )
    assert response.status_code == 404
    assert "대화를 찾을 수 없습니다" in response.json()["detail"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM live_voice_sessions").fetchone()[0] == 0


def test_token_uses_server_created_opaque_ids_and_minimal_signed_grants(
    live_voice_context, monkeypatch, caplog
):
    dispatches: list[tuple[str, str]] = []

    async def dispatch(room_name: str, session_id: str) -> str:
        dispatches.append((room_name, session_id))
        return "synthetic-dispatch-id"

    client = _ready_client(live_voice_context, monkeypatch, dispatch=dispatch)
    response = client.post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["server_url"] == "wss://livekit.example.test"
    assert result["expires_in_seconds"] == 600
    assert API_SECRET not in response.text
    claims = jwt.decode(
        result["participant_token"], API_SECRET, algorithms=["HS256"], options={"verify_aud": False}
    )
    assert claims["iss"] == API_KEY  # the standard LiveKit JWT issuer identifies the API key
    assert claims["exp"] - claims["nbf"] <= 600
    grant = claims["video"]
    assert grant["roomJoin"] is True
    assert grant["canPublish"] is True
    assert grant["canPublishSources"] == ["microphone"]
    assert grant["canSubscribe"] is True
    assert grant["canPublishData"] is False
    assert grant["canUpdateOwnMetadata"] is False
    for denied in (
        "roomCreate",
        "roomList",
        "roomRecord",
        "roomAdmin",
        "ingressAdmin",
        "agent",
        "canManageAgentSession",
        "canSubscribeMetrics",
    ):
        assert grant[denied] is False

    with get_db() as conn:
        row = conn.execute("SELECT * FROM live_voice_sessions").fetchone()
    assert row is not None
    assert re.fullmatch(r"[0-9a-f]{32}", row["id"])
    assert re.fullmatch(r"lv_[0-9a-f]{36}", row["room_name"])
    assert re.fullmatch(r"mic_[0-9a-f]{36}", row["participant_identity"])
    assert row["status"] == "starting"
    assert row["dispatch_id"] == "synthetic-dispatch-id"
    assert row["conversation_id"] == live_voice_context["conversation_id"]
    assert row["user_id"] != "voice-owner@example.com"
    assert dispatches == [(row["room_name"], row["id"])]
    assert API_SECRET not in caplog.text
    assert "voice-owner@example.com" not in row["room_name"] + row["participant_identity"]

    second = client.post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )
    assert second.status_code == 409
    assert len(dispatches) == 1


def test_dispatch_failure_deletes_room_and_closes_session(live_voice_context, monkeypatch, caplog):
    cleanup_calls: list[tuple[str, str | None, bool]] = []

    async def failed_dispatch(_room_name: str, _session_id: str) -> str:
        raise RuntimeError("synthetic private LiveKit failure")

    async def cleanup(room_name: str, dispatch_id: str | None, *, delete_room: bool = True) -> None:
        cleanup_calls.append((room_name, dispatch_id, delete_room))

    monkeypatch.setattr(live_voice_service, "dispatch_agent_worker", failed_dispatch)
    monkeypatch.setattr(live_voice_service, "cleanup_live_voice_resources", cleanup)
    response = live_voice_context["client"].post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )

    assert response.status_code == 503
    assert "synthetic private LiveKit failure" not in response.text
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0][1:] == (None, True)
    with get_db() as conn:
        row = conn.execute("SELECT status,dispatch_id FROM live_voice_sessions").fetchone()
    assert row["status"] == "closed"
    assert row["dispatch_id"] is None
    assert "synthetic private LiveKit failure" not in caplog.text


def test_expired_starting_dispatch_is_cleaned_before_worker_activation(live_voice_context, monkeypatch):
    _ready_client(live_voice_context, monkeypatch)
    response = live_voice_context["client"].post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )
    assert response.status_code == 200
    cleanup_calls: list[tuple[str, str | None, bool]] = []

    async def cleanup(room_name: str, dispatch_id: str | None, *, delete_room: bool = True) -> None:
        cleanup_calls.append((room_name, dispatch_id, delete_room))

    monkeypatch.setattr(live_voice_service, "cleanup_live_voice_resources", cleanup)
    with get_db() as conn:
        conn.execute(
            "UPDATE live_voice_sessions SET expires_at='2000-01-01T00:00:00+00:00'"
        )
        row = conn.execute("SELECT id,room_name,dispatch_id FROM live_voice_sessions").fetchone()

    activated = asyncio.run(
        live_voice_service.activate_worker_session(row["id"], row["room_name"])
    )

    assert activated is None
    assert cleanup_calls == [(row["room_name"], row["dispatch_id"], True)]
    with get_db() as conn:
        stored = conn.execute("SELECT status,closed_at FROM live_voice_sessions").fetchone()
    assert stored["status"] == "closed"
    assert stored["closed_at"]


def test_worker_cleanup_cancels_dispatch_and_deletes_room(live_voice_context, monkeypatch):
    _ready_client(live_voice_context, monkeypatch)
    response = live_voice_context["client"].post(
        "/api/voice/token",
        headers=_csrf(live_voice_context),
        json={"conversation_id": live_voice_context["conversation_id"]},
    )
    assert response.status_code == 200
    with get_db() as conn:
        row = conn.execute("SELECT id,room_name,dispatch_id FROM live_voice_sessions").fetchone()
    calls: list[tuple[str, str | None, bool]] = []

    async def cleanup(room_name: str, dispatch_id: str | None, *, delete_room: bool = True) -> None:
        calls.append((room_name, dispatch_id, delete_room))

    monkeypatch.setattr(live_voice_service, "cleanup_live_voice_resources", cleanup)
    asyncio.run(live_voice_service.close_worker_session(row["id"]))

    assert calls == [(row["room_name"], row["dispatch_id"], True)]
    with get_db() as conn:
        assert conn.execute("SELECT status FROM live_voice_sessions").fetchone()[0] == "closed"
