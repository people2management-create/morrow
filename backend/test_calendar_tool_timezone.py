"""D12b: agent calendar tools answer in APP_TIMEZONE, storage and REST stay UTC.

Every Google call is a fake and every instant is synthetic, so no real API is used.
"""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import calendar as calendar_routes
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


def _make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "calendar-tz.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def _signup(client: TestClient, email: str = "d12b-timezone@example.com") -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user_id = client.get("/api/me", headers=headers).json()["id"]
    return headers, user_id


def _connect_google(user_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (user_id, "synthetic-token-placeholder", "2030-01-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00"),
        )


def _connect_demo(user_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) "
            "VALUES(?, 'demo-calendar', 1, '[]', '2027-01-01T00:00:00+00:00') "
            "ON CONFLICT(user_id,provider) DO UPDATE SET connected=1,scopes_json='[]',updated_at=excluded.updated_at",
            (user_id,),
        )


def _insert_event(
    user_id: str,
    event_id: str,
    starts_at: str,
    ends_at: str,
    title: str = "합성 일정",
) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event_id, user_id, title, starts_at, ends_at, "", "2027-01-01T00:00:00+00:00"),
        )


def _run(name: str, user_id: str, args: dict):
    tool = build_registry().get(name)
    return tool.run(ToolContext(user_id=user_id), tool.validate_args(args))


def _propose(user_id: str, args: dict):
    tool = build_registry().get("calendar_propose_event")
    return tool.request_approval(ToolContext(user_id=user_id), tool.validate_args(args))


def _fake_google(pages: list[dict]):
    def handler(user_id: str, method: str, path: str, *, params=None, body=None) -> httpx.Response:
        payload = pages[0] if pages else {"items": []}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", "https://example.test/calendar"))

    return handler


def test_calendar_list_events_renders_utc_storage_in_app_timezone(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client)
    _insert_event(user_id, "utc-event", "2026-12-09T05:00:00+00:00", "2026-12-09T06:00:00+00:00")
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([]))

    result = _run(
        "calendar_list_events",
        user_id,
        {"provider": "local", "start_at": "2026-12-09T00:00:00+09:00", "end_at": "2026-12-10T00:00:00+09:00"},
    )

    assert result.ok is True
    event = result.content["events"][0]
    assert event["starts_at"] == "2026-12-09T14:00:00+09:00"
    assert event["ends_at"] == "2026-12-09T15:00:00+09:00"

    # The stored row is untouched: still the UTC instant that was written.
    with get_db() as conn:
        row = conn.execute("SELECT starts_at,ends_at FROM calendar_events WHERE id=?", ("utc-event",)).fetchone()
    assert row["starts_at"] == "2026-12-09T05:00:00+00:00"
    assert row["ends_at"] == "2026-12-09T06:00:00+00:00"


def test_calendar_list_events_uses_the_configured_app_timezone(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_TIMEZONE", "America/New_York")
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12b-other-zone@example.com")
    _insert_event(user_id, "zone-event", "2027-01-05T00:30:00+00:00", "2027-01-05T01:30:00+00:00")
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([]))

    result = _run(
        "calendar_list_events",
        user_id,
        {"provider": "local", "start_at": "2027-01-04T00:00:00+00:00", "end_at": "2027-01-06T00:00:00+00:00"},
    )

    assert result.ok is True
    event = result.content["events"][0]
    assert event["starts_at"] == "2027-01-04T19:30:00-05:00"
    assert event["ends_at"] == "2027-01-04T20:30:00-05:00"


def test_calendar_list_events_converts_demo_and_google_output(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12b-demo-google@example.com")
    _connect_google(user_id)
    _connect_demo(user_id)
    _insert_event(user_id, "demo-event", "2027-02-01T00:00:00+00:00", "2027-02-01T01:00:00+00:00")
    google_page = {
        "items": [
            {
                "id": "google-event",
                "summary": "합성 Google 일정",
                "start": {"dateTime": "2027-02-01T09:00:00+00:00"},
                "end": {"dateTime": "2027-02-01T10:00:00+00:00"},
            }
        ]
    }
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([google_page]))

    window = {"start_at": "2027-02-01T00:00:00+00:00", "end_at": "2027-02-02T00:00:00+00:00"}
    demo = _run("calendar_list_events", user_id, {**window, "provider": "demo-calendar"})
    assert demo.content["provider"] == "demo-calendar"
    assert demo.content["events"][0]["starts_at"] == "2027-02-01T09:00:00+09:00"

    google = _run("calendar_list_events", user_id, {**window, "provider": "google-calendar"})
    assert google.content["events"][0]["starts_at"] == "2027-02-01T18:00:00+09:00"

    combined = _run("calendar_list_events", user_id, window)
    assert combined.content["google_status"] == "connected"
    rendered = {event["id"]: event for event in combined.content["events"]}
    assert rendered["demo-event"]["starts_at"] == "2027-02-01T09:00:00+09:00"
    assert rendered["google-event"]["starts_at"] == "2027-02-01T18:00:00+09:00"


def test_calendar_list_events_keeps_all_day_google_dates(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12b-all-day@example.com")
    _connect_google(user_id)
    page = {
        "items": [
            {
                "id": "all-day",
                "summary": "합성 종일 일정",
                "start": {"date": "2027-03-01"},
                "end": {"date": "2027-03-02"},
            }
        ]
    }
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([page]))

    result = _run(
        "calendar_list_events",
        user_id,
        {"provider": "google-calendar", "start_at": "2027-03-01T00:00:00+09:00", "end_at": "2027-03-03T00:00:00+09:00"},
    )

    assert result.ok is True
    assert result.content["events"][0]["starts_at"] == "2027-03-01"
    assert result.content["events"][0]["ends_at"] == "2027-03-02"


def test_calendar_propose_event_reports_the_window_in_app_timezone(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12b-propose@example.com")
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([]))

    pending = _propose(
        user_id,
        {
            "title": "합성 제안 일정",
            "starts_at": "2026-12-09T14:00:00+09:00",
            "ends_at": "2026-12-09T15:00:00+09:00",
            "provider": "local",
        },
    )

    assert pending.ok is True
    assert pending.content["provider"] == "local"
    assert pending.content["starts_at"] == "2026-12-09T14:00:00+09:00"
    assert pending.content["ends_at"] == "2026-12-09T15:00:00+09:00"

    # The stored approval payload still carries the UTC instants.
    with get_db() as conn:
        row = conn.execute("SELECT payload_json FROM approvals WHERE id=?", (pending.approval_id,)).fetchone()
    assert '"starts_at": "2026-12-09T05:00+00:00"' in row["payload_json"]
    assert '"ends_at": "2026-12-09T06:00+00:00"' in row["payload_json"]


def test_calendar_slot_tools_render_the_app_timezone_not_the_request_zone(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12b-slots@example.com")
    _insert_event(user_id, "blocked", "2026-12-09T05:30:00+00:00", "2026-12-09T06:00:00+00:00", title="합성 오전 일정")
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([]))

    free = _run(
        "calendar_find_free_slots",
        user_id,
        {
            "provider": "local",
            "start_at": "2026-12-09T00:00:00+00:00",  # request made in UTC
            "end_at": "2026-12-09T02:00:00+00:00",
            "duration_minutes": 30,
        },
    )
    assert free.ok is True
    assert free.content["slots"][0] == {
        "starts_at": "2026-12-09T09:00:00+09:00",
        "ends_at": "2026-12-09T09:30:00+09:00",
    }
    assert "2026-12-09T14:30:00+09:00" not in {slot["starts_at"] for slot in free.content["slots"]}

    conflicts = _run(
        "calendar_check_conflicts",
        user_id,
        {
            "provider": "local",
            "start_at": "2026-12-09T14:00:00+09:00",
            "end_at": "2026-12-09T16:00:00+09:00",
        },
    )
    assert conflicts.ok is True
    assert conflicts.content["conflicts"][0]["id"] == "blocked"
    assert conflicts.content["conflicts"][0]["starts_at"] == "2026-12-09T14:30:00+09:00"
    assert conflicts.content["conflicts"][0]["ends_at"] == "2026-12-09T15:00:00+09:00"


def test_rest_calendar_routes_and_storage_stay_utc(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)
    client = _make_client(tmp_path, monkeypatch)
    headers, user_id = _signup(client, "d12b-rest@example.com")
    _connect_demo(user_id)  # /api/calendar/events keeps its demo-calendar gate
    monkeypatch.setattr(calendar_routes, "google_calendar_request", _fake_google([]))

    created = client.post(
        "/api/calendar/local/events",
        headers=headers,
        json={
            "title": "합성 REST 일정",
            "starts_at": "2026-12-09T14:00:00+09:00",
            "ends_at": "2026-12-09T15:00:00+09:00",
        },
    )
    assert created.status_code == 200, created.text
    event_id = created.json()["id"]
    assert created.json()["starts_at"] == "2026-12-09T05:00+00:00"
    assert created.json()["ends_at"] == "2026-12-09T06:00+00:00"

    with get_db() as conn:
        row = conn.execute("SELECT starts_at,ends_at FROM calendar_events WHERE id=?", (event_id,)).fetchone()
    assert row["starts_at"] == "2026-12-09T05:00+00:00"
    assert row["ends_at"] == "2026-12-09T06:00+00:00"

    params = {"start": "2026-12-09T00:00:00+09:00", "end": "2026-12-10T00:00:00+09:00"}
    listed = client.get("/api/calendar/local/events", headers=headers, params=params)
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["starts_at"] == "2026-12-09T05:00+00:00"

    combined = client.get("/api/calendar/combined", headers=headers, params=params)
    assert combined.status_code == 200, combined.text
    body = combined.json()
    assert body["google_status"] == "disconnected"
    assert body["local"][0]["starts_at"] == "2026-12-09T05:00+00:00"
    assert body["local"][0]["source"] == "local"

    every = client.get("/api/calendar/events", headers=headers)
    assert every.status_code == 200, every.text
    assert every.json()[0]["starts_at"] == "2026-12-09T05:00+00:00"

    # The agent tool reading the same row answers in APP_TIMEZONE.
    tool_result = _run(
        "calendar_list_events",
        user_id,
        {"provider": "local", "start_at": "2026-12-09T00:00:00+09:00", "end_at": "2026-12-10T00:00:00+09:00"},
    )
    assert tool_result.content["events"][0]["starts_at"] == "2026-12-09T14:00:00+09:00"
