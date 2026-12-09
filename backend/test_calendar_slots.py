from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import main as api
from app import config
from app.database import get_db
from app.services import calendar_slots
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


def _make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "calendar.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def _signup(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _user_id(headers: dict[str, str]) -> str:
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
    assert row is not None
    return str(row["user_id"])


def _connect_demo(user_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) "
            "VALUES(?, 'demo-calendar', 1, '[]', '2027-01-01T00:00:00+00:00') "
            "ON CONFLICT(user_id,provider) DO UPDATE SET connected=1,scopes_json='[]',updated_at=excluded.updated_at",
            (user_id,),
        )


def _utc_iso(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat(timespec="minutes")


def _insert_event(user_id: str, event_id: str, title: str, start: str, end: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) "
            "VALUES(?,?,?,?,?,'','2027-01-01T00:00:00+00:00')",
            (event_id, user_id, title, _utc_iso(start), _utc_iso(end)),
        )


def _run(name: str, user_id: str, args: dict):
    tool = build_registry().get(name)
    return tool.run(ToolContext(user_id=user_id), tool.validate_args(args))


def test_calendar_tools_are_read_only_and_preserve_existing_registry_prefix(monkeypatch):
    monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
    registry = build_registry()
    existing_prefix = [
        "web_search",
        "read_document",
        "search_documents",
        "list_memories",
        "save_memory_proposal",
        "calendar_list_events",
        "calendar_propose_event",
        "generate_image",
        "current_time",
        "search_memories",
    ]
    assert registry.names()[: len(existing_prefix)] == existing_prefix

    for name in ("calendar_find_free_slots", "calendar_check_conflicts"):
        tool = registry.get(name)
        assert tool.risk == "read"
        assert tool.request_approval is None
        assert tool.parameters["additionalProperties"] is False
    with pytest.raises(ValidationError):
        registry.get("calendar_check_conflicts").validate_args(
            {
                "start_at": "2027-01-05T09:00:00+09:00",
                "end_at": "2027-01-05T10:00:00+09:00",
                "unexpected": True,
            }
        )


def test_demo_calendar_free_slots_conflicts_and_user_isolation(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    first_headers = _signup(client, "calendar-one@example.com")
    second_headers = _signup(client, "calendar-two@example.com")
    first_user = _user_id(first_headers)
    second_user = _user_id(second_headers)
    _connect_demo(first_user)
    _connect_demo(second_user)

    _insert_event(first_user, "first-before", "Synthetic morning event", "2027-01-05T09:30:00+09:00", "2027-01-05T10:00:00+09:00")
    _insert_event(first_user, "first-after", "Synthetic later event", "2027-01-05T11:00:00+09:00", "2027-01-05T11:15:00+09:00")
    _insert_event(second_user, "other-user", "Other user's event", "2027-01-05T10:00:00+09:00", "2027-01-05T11:00:00+09:00")

    free = _run(
        "calendar_find_free_slots",
        first_user,
        {
            "provider": "demo-calendar",
            "start_at": "2027-01-05T09:00:00+09:00",
            "end_at": "2027-01-05T12:00:00+09:00",
            "duration_minutes": 60,
        },
    )
    assert free.ok is True
    assert free.untrusted is True
    assert free.content["provider"] == "demo-calendar"
    assert free.content["slots"] == [
        {"starts_at": "2027-01-05T10:00:00+09:00", "ends_at": "2027-01-05T11:00:00+09:00"}
    ]

    boundary = _run(
        "calendar_check_conflicts",
        first_user,
        {
            "provider": "demo-calendar",
            "start_at": "2027-01-05T10:00:00+09:00",
            "end_at": "2027-01-05T11:00:00+09:00",
        },
    )
    assert boundary.ok is True
    assert boundary.content["has_conflict"] is False

    overlap = _run(
        "calendar_check_conflicts",
        first_user,
        {
            "provider": "demo-calendar",
            "start_at": "2027-01-05T10:30:00+09:00",
            "end_at": "2027-01-05T11:30:00+09:00",
        },
    )
    assert overlap.content["has_conflict"] is True
    assert [event["id"] for event in overlap.content["conflicts"]] == ["first-after"]
    assert overlap.untrusted is True


def test_google_calendar_lookup_uses_mocked_read_request_and_handles_all_day_events(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    headers = _signup(client, "google-calendar@example.com")
    user_id = _user_id(headers)
    with get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (user_id, "synthetic-token-placeholder", "2027-01-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00"),
        )

    calls: list[dict] = []

    def fake_google_request(request_user, method, path, *, params=None, body=None):
        calls.append({"user_id": request_user, "method": method, "path": path, "params": params, "body": body})
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "all-day-event",
                        "summary": "Synthetic all-day event",
                        "start": {"date": "2027-02-01"},
                        "end": {"date": "2027-02-02"},
                    },
                    {
                        "id": "timed-event",
                        "summary": "Synthetic timed event",
                        "start": {"dateTime": "2027-02-01T10:00:00+09:00"},
                        "end": {"dateTime": "2027-02-01T11:00:00+09:00"},
                    },
                    {
                        "id": "transparent-event",
                        "summary": "Synthetic transparent event",
                        "transparency": "transparent",
                        "start": {"dateTime": "2027-02-01T11:00:00+09:00"},
                        "end": {"dateTime": "2027-02-01T12:00:00+09:00"},
                    },
                ]
            },
            request=httpx.Request("GET", "https://example.com/calendar"),
        )

    monkeypatch.setattr(calendar_slots, "google_calendar_request", fake_google_request)
    result = _run(
        "calendar_check_conflicts",
        user_id,
        {
            "provider": "google-calendar",
            "start_at": "2027-02-01T08:00:00+09:00",
            "end_at": "2027-02-01T09:00:00+09:00",
        },
    )
    assert result.ok is True
    assert [event["id"] for event in result.content["conflicts"]] == ["all-day-event"]
    assert calls[0]["user_id"] == user_id
    assert calls[0]["method"] == "GET"
    assert calls[0]["path"] == "calendars/primary/events"
    assert calls[0]["params"]["singleEvents"] == "true"
    assert calls[0]["params"]["timeMin"] == "2027-01-31T23:00:00Z"


def test_unconnected_calendar_reads_the_own_calendar_without_calling_google(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    headers = _signup(client, "calendar-unconnected@example.com")
    user_id = _user_id(headers)
    _insert_event(user_id, "own-event", "Synthetic own event", "2027-03-01T09:30:00+09:00", "2027-03-01T10:00:00+09:00")

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("unconnected calendars must not call the Google API")

    monkeypatch.setattr(calendar_slots, "google_calendar_request", unexpected_request)
    result = _run(
        "calendar_find_free_slots",
        user_id,
        {
            "start_at": "2027-03-01T09:00:00+09:00",
            "end_at": "2027-03-01T12:00:00+09:00",
            "duration_minutes": 30,
        },
    )
    assert result.ok is True
    assert result.content["provider"] == "local"
    assert "연결된 캘린더가 없습니다" not in result.summary
    assert result.content["slots"][0] == {
        "starts_at": "2027-03-01T09:00:00+09:00",
        "ends_at": "2027-03-01T09:30:00+09:00",
    }
    slot_starts = {slot["starts_at"] for slot in result.content["slots"]}
    assert "2027-03-01T09:30:00+09:00" not in slot_starts  # the own event blocks this half hour
    assert "2027-03-01T10:00:00+09:00" in slot_starts


def test_unconnected_calendar_conflict_check_still_uses_only_the_own_calendar(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    headers = _signup(client, "calendar-unconnected-conflict@example.com")
    user_id = _user_id(headers)
    _insert_event(user_id, "own-event", "Synthetic own event", "2027-03-01T09:00:00+09:00", "2027-03-01T10:00:00+09:00")

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("unconnected calendars must not call the Google API")

    monkeypatch.setattr(calendar_slots, "google_calendar_request", unexpected_request)
    result = _run(
        "calendar_check_conflicts",
        user_id,
        {
            "start_at": "2027-03-01T09:30:00+09:00",
            "end_at": "2027-03-01T10:30:00+09:00",
        },
    )
    assert result.ok is True
    assert result.content["provider"] == "local"
    assert result.content["has_conflict"] is True


def test_invalid_or_oversized_time_ranges_fail_without_calendar_access():
    tool = build_registry().get("calendar_check_conflicts")
    naive = tool.run(
        ToolContext(user_id="synthetic-user"),
        tool.validate_args(
            {"start_at": "2027-03-01T09:00:00", "end_at": "2027-03-01T10:00:00"}
        ),
    )
    assert naive.ok is False
    assert "시간대 정보" in naive.summary

    oversized = tool.run(
        ToolContext(user_id="synthetic-user"),
        tool.validate_args(
            {"start_at": "2027-01-01T00:00:00+00:00", "end_at": "2027-04-02T00:00:00+00:00"}
        ),
    )
    assert oversized.ok is False
    assert "최대 90일" in oversized.summary
