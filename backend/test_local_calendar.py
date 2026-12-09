"""D11 local calendar: its own CRUD, the combined Google overlay, and unchanged legacy paths.

The whole point of the track is that 「일정」 works with no demo- or Google-calendar
connection at all, so every test here starts from a fresh account whose demo calendar is
``connected=0`` and that has no Google token.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import httpx
import pytest
from urllib.parse import urlencode
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import local_calendar


WINDOW_START = "2026-12-01T00:00:00+09:00"
WINDOW_END = "2026-12-31T23:59:00+09:00"
QUERY = "?" + urlencode({"start": WINDOW_START, "end": WINDOW_END})
GOOGLE_ENV = {
    "GOOGLE_CLIENT_ID": "test-client-id",
    "GOOGLE_CLIENT_SECRET": "test-client-secret",
    "GOOGLE_REDIRECT_URI": "http://localhost:3000/api/integrations/google-calendar/callback",
    "GOOGLE_TOKEN_ENCRYPTION_KEY": "test-encryption-key",
}


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "local-calendar.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def signup(client: TestClient, email: str = "d11-test@example.com") -> tuple[dict[str, str], str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['token']}"}
    user_id = client.get("/api/me", headers=headers).json()["id"]
    return headers, user_id


def create_event(client: TestClient, headers: dict[str, str], **overrides) -> dict:
    body = {
        "title": "치과 정기 검진",
        "starts_at": "2026-12-10T10:00:00+09:00",
        "ends_at": "2026-12-10T11:00:00+09:00",
        "notes": "보험 카드 챙기기",
    }
    body.update(overrides)
    response = client.post("/api/calendar/local/events", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def enable_google(monkeypatch, user_id: str) -> None:
    """Pretend the account is connected: config present plus a stored token row."""
    for name, value in GOOGLE_ENV.items():
        monkeypatch.setenv(name, value)
    with api.get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (user_id, "fixture-token-blob", "2030-01-01T00:00:00+00:00", "2026-12-09T00:00:00+00:00"),
        )


def fake_response(payload: dict) -> httpx.Response:
    """A 200 response with a request attached, so ``raise_for_status`` behaves normally."""
    return httpx.Response(
        200,
        json=payload,
        request=httpx.Request("GET", "https://www.googleapis.com/calendar/v3/calendars/primary/events"),
    )


def as_utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def test_local_event_crud_works_without_demo_or_google_connection(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)

    # Neither connection exists: the demo calendar stays disconnected and there is no token.
    integrations = {item["provider"]: item for item in client.get("/api/integrations", headers=headers).json()}
    assert integrations["demo-calendar"]["connected"] is False
    with api.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM google_tokens").fetchone()[0] == 0

    created = create_event(client, headers)
    assert created["title"] == "치과 정기 검진"
    assert created["notes"] == "보험 카드 챙기기"
    assert as_utc(created["starts_at"]) == datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)
    assert as_utc(created["ends_at"]) == datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)

    listed = client.get(f"/api/calendar/local/events{QUERY}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()] == [created["id"]]

    patched = client.patch(
        f"/api/calendar/local/events/{created['id']}",
        headers=headers,
        json={"title": "치과 정기 검진(변경)", "notes": "보험 카드·신분증"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["title"] == "치과 정기 검진(변경)"
    assert patched.json()["notes"] == "보험 카드·신분증"
    assert patched.json()["starts_at"] == created["starts_at"]

    moved = client.patch(
        f"/api/calendar/local/events/{created['id']}",
        headers=headers,
        json={"starts_at": "2026-12-11T09:00:00+09:00", "ends_at": "2026-12-11T09:30:00+09:00"},
    )
    assert moved.status_code == 200, moved.text
    assert as_utc(moved.json()["starts_at"]) == datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)

    deleted = client.delete(f"/api/calendar/local/events/{created['id']}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"id": created["id"], "deleted": True}
    assert client.get(f"/api/calendar/local/events{QUERY}", headers=headers).json() == []
    assert client.delete(f"/api/calendar/local/events/{created['id']}", headers=headers).status_code == 404


def test_range_returns_only_overlapping_events(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)

    before = create_event(
        client,
        headers,
        title="범위 이전",
        starts_at="2026-11-28T09:00:00+09:00",
        ends_at="2026-11-28T10:00:00+09:00",
    )
    straddling = create_event(
        client,
        headers,
        title="범위에 걸침",
        starts_at="2026-11-30T23:00:00+09:00",
        ends_at="2026-12-01T01:00:00+09:00",
    )
    inside = create_event(client, headers, title="범위 안")
    after = create_event(
        client,
        headers,
        title="범위 이후",
        starts_at="2027-01-02T09:00:00+09:00",
        ends_at="2027-01-02T10:00:00+09:00",
    )

    listed = client.get(f"/api/calendar/local/events{QUERY}", headers=headers).json()
    assert {item["id"] for item in listed} == {straddling["id"], inside["id"]}
    assert before["id"] not in {item["id"] for item in listed}
    assert after["id"] not in {item["id"] for item in listed}

    # The half-open window starts exactly at the straddling event's end → excluded.
    edge_query = "?" + urlencode(
        {"start": "2026-12-01T01:00:00+09:00", "end": "2026-12-02T00:00:00+09:00"}
    )
    edge = client.get(f"/api/calendar/local/events{edge_query}", headers=headers)
    assert edge.status_code == 200, edge.text
    assert edge.json() == []


def test_another_users_event_is_404_and_lists_stay_isolated(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    owner_headers, owner_id = signup(client, "d11-owner@example.com")
    other_headers, other_id = signup(client, "d11-other@example.com")
    assert owner_id != other_id

    created = create_event(client, owner_headers, title="내 일정")

    assert client.get(f"/api/calendar/local/events{QUERY}", headers=other_headers).json() == []
    patch = client.patch(
        f"/api/calendar/local/events/{created['id']}", headers=other_headers, json={"title": "가로채기"}
    )
    assert patch.status_code == 404, patch.text
    delete = client.delete(f"/api/calendar/local/events/{created['id']}", headers=other_headers)
    assert delete.status_code == 404, delete.text
    missing = client.patch("/api/calendar/local/events/does-not-exist", headers=owner_headers, json={"title": "x"})
    assert missing.status_code == 404, missing.text

    # The owner's event survived both attempts.
    assert [item["id"] for item in client.get(f"/api/calendar/local/events{QUERY}", headers=owner_headers).json()] == [
        created["id"]
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"starts_at": "2026-12-10T10:00:00+09:00", "ends_at": "2026-12-10T10:00:00+09:00"},
        {"starts_at": "2026-12-10T11:00:00+09:00", "ends_at": "2026-12-10T10:00:00+09:00"},
        {"starts_at": "2026-12-10T10:00:00", "ends_at": "2026-12-10T11:00:00"},
        {"starts_at": "2026-12-10T10:00:00+09:00", "ends_at": "2026-12-10T11:00:00"},
        {"starts_at": "not-a-date", "ends_at": "2026-12-10T11:00:00+09:00"},
        {"starts_at": "2026-12-10T10:00:00+09:00", "ends_at": "2026-12-10T11:00:00+09:00", "title": "   "},
    ],
)
def test_invalid_event_times_and_titles_are_422(tmp_path, monkeypatch, body):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)
    payload = {"title": "일정", **body}
    response = client.post("/api/calendar/local/events", headers=headers, json=payload)
    assert response.status_code == 422, response.text


def test_range_window_is_capped_at_ninety_days(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)

    exactly_ninety = client.get(
        "/api/calendar/local/events"
        + "?"
        + urlencode({"start": "2026-12-01T00:00:00+09:00", "end": "2027-03-01T00:00:00+09:00"}),
        headers=headers,
    )
    assert exactly_ninety.status_code == 200, exactly_ninety.text

    too_long = client.get(
        "/api/calendar/local/events"
        + "?"
        + urlencode({"start": "2026-12-01T00:00:00+09:00", "end": "2027-03-01T00:01:00+09:00"}),
        headers=headers,
    )
    assert too_long.status_code == 422, too_long.text
    assert "90일" in too_long.json()["detail"]

    inverted = client.get(
        "/api/calendar/local/events"
        + "?"
        + urlencode({"start": "2026-12-02T00:00:00+09:00", "end": "2026-12-01T00:00:00+09:00"}),
        headers=headers,
    )
    assert inverted.status_code == 422, inverted.text

    naive = client.get(
        "/api/calendar/local/events"
        + "?"
        + urlencode({"start": "2026-12-01T00:00:00", "end": "2026-12-02T00:00:00"}),
        headers=headers,
    )
    assert naive.status_code == 422, naive.text

    combined_too_long = client.get(
        "/api/calendar/combined"
        + "?"
        + urlencode({"start": "2026-12-01T00:00:00+09:00", "end": "2027-03-02T00:00:00+09:00"}),
        headers=headers,
    )
    assert combined_too_long.status_code == 422, combined_too_long.text


def test_patch_without_fields_or_with_bad_times_is_422(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)
    created = create_event(client, headers)

    empty = client.patch(f"/api/calendar/local/events/{created['id']}", headers=headers, json={})
    assert empty.status_code == 422, empty.text

    bad_end = client.patch(
        f"/api/calendar/local/events/{created['id']}", headers=headers, json={"ends_at": "2026-12-10T09:00:00+09:00"}
    )
    assert bad_end.status_code == 422, bad_end.text


def test_combined_serves_local_events_when_google_fails(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    enable_google(monkeypatch, user_id)
    created = create_event(client, headers)

    def boom(*_args, **_kwargs):
        raise httpx.TimeoutException("google did not answer")

    monkeypatch.setattr(local_calendar, "google_calendar_request", boom)

    response = client.get(f"/api/calendar/combined{QUERY}", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["google_status"] == "error"
    assert payload["google"] == []
    assert [item["id"] for item in payload["local"]] == [created["id"]]
    assert payload["local"][0]["source"] == "local"

    def explode(*_args, **_kwargs):
        raise RuntimeError("unexpected google failure")

    monkeypatch.setattr(local_calendar, "google_calendar_request", explode)
    again = client.get(f"/api/calendar/combined{QUERY}", headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["google_status"] == "error"
    assert [item["id"] for item in again.json()["local"]] == [created["id"]]


def test_combined_stops_waiting_for_a_hanging_google_call(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    enable_google(monkeypatch, user_id)
    created = create_event(client, headers)
    release = threading.Event()

    def hang(*_args, **_kwargs):
        release.wait(30)
        return fake_response({"items": []})

    monkeypatch.setattr(local_calendar, "google_calendar_request", hang)
    monkeypatch.setattr(local_calendar, "GOOGLE_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    response = client.get(f"/api/calendar/combined{QUERY}", headers=headers)
    elapsed = time.monotonic() - started
    release.set()

    assert response.status_code == 200, response.text
    assert response.json()["google_status"] == "error"
    assert [item["id"] for item in response.json()["local"]] == [created["id"]]
    assert elapsed < 5.0, f"the overlay waited {elapsed:.1f}s instead of the configured ceiling"


def test_combined_never_calls_google_without_a_connection(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)
    calls: list[dict] = []

    def fake_google(*_args, **kwargs):
        calls.append(kwargs)
        return fake_response({"items": []})

    monkeypatch.setattr(local_calendar, "google_calendar_request", fake_google)

    response = client.get(f"/api/calendar/combined{QUERY}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["google_status"] == "disconnected"
    assert response.json() == {"local": [], "google": [], "google_status": "disconnected"}
    assert calls == []


def test_combined_overlays_google_events_read_only(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, user_id = signup(client)
    enable_google(monkeypatch, user_id)
    local_event = create_event(client, headers)
    sent_params: list[dict] = []

    def fake_google(*_args, **kwargs):
        sent_params.append(kwargs.get("params") or {})
        return fake_response(
            {
                "items": [
                    {
                        "id": "google-1",
                        "summary": "Google 회의",
                        "description": "화상 회의",
                        "start": {"dateTime": "2026-12-10T14:00:00+09:00"},
                        "end": {"dateTime": "2026-12-10T15:00:00+09:00"},
                    },
                    {
                        "id": "google-2",
                        "summary": "종일 휴가",
                        "start": {"date": "2026-12-24"},
                        "end": {"date": "2026-12-25"},
                    },
                ]
            },
        )

    monkeypatch.setattr(local_calendar, "google_calendar_request", fake_google)

    response = client.get(f"/api/calendar/combined{QUERY}", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["google_status"] == "connected"
    assert [item["id"] for item in payload["local"]] == [local_event["id"]]

    google = {item["id"]: item for item in payload["google"]}
    assert set(google) == {"google-1", "google-2"}
    assert all(item["source"] == "google" and item["read_only"] is True for item in google.values())
    assert google["google-1"]["title"] == "Google 회의"
    assert as_utc(google["google-1"]["starts_at"]) == datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)
    assert google["google-2"]["title"] == "종일 휴가"
    assert as_utc(google["google-2"]["starts_at"]) == datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
    assert as_utc(google["google-2"]["ends_at"]) == datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)

    params = sent_params[0]
    assert params["singleEvents"] == "true"
    assert params["timeMin"].endswith("Z") and params["timeMax"].endswith("Z")


def test_existing_calendar_endpoints_keep_the_demo_gate_and_approval_flow(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    headers, _ = signup(client)

    gated_list = client.get("/api/calendar/events", headers=headers)
    assert gated_list.status_code == 403, gated_list.text
    assert "데모 캘린더" in gated_list.json()["detail"]
    gated_proposal = client.post(
        "/api/calendar/proposals",
        headers=headers,
        json={
            "title": "승인 흐름 확인",
            "starts_at": "2026-12-15T10:00:00+09:00",
            "ends_at": "2026-12-15T11:00:00+09:00",
            "provider": "demo-calendar",
        },
    )
    assert gated_proposal.status_code == 403, gated_proposal.text

    assert client.post("/api/integrations/demo-calendar/connect", headers=headers).status_code == 200
    assert client.get("/api/calendar/events", headers=headers).json() == []

    proposal = client.post(
        "/api/calendar/proposals",
        headers=headers,
        json={
            "title": "승인 흐름 확인",
            "starts_at": "2026-12-15T10:00:00+09:00",
            "ends_at": "2026-12-15T11:00:00+09:00",
            "provider": "demo-calendar",
            "idempotency_key": "d11-approval-flow",
        },
    )
    assert proposal.status_code == 200, proposal.text
    approval = proposal.json()
    assert approval["status"] == "pending"

    approved = client.post(f"/api/approvals/{approval['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    events = client.get("/api/calendar/events", headers=headers).json()
    assert [item["title"] for item in events] == ["승인 흐름 확인"]

    # The approved demo event is a local calendar row, so the always-on tab shows it too.
    combined = client.get(f"/api/calendar/combined{QUERY}", headers=headers).json()
    assert [item["title"] for item in combined["local"]] == ["승인 흐름 확인"]
    assert combined["google_status"] == "disconnected"


def test_local_writes_use_the_same_csrf_rule_as_other_write_routes(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    signup(client, "d11-csrf@example.com")
    csrf = client.cookies.get("morrow_csrf")
    assert csrf

    body = {
        "title": "CSRF 확인",
        "starts_at": "2026-12-18T10:00:00+09:00",
        "ends_at": "2026-12-18T11:00:00+09:00",
    }
    without_header = client.post("/api/calendar/local/events", json=body)
    assert without_header.status_code == 403, without_header.text

    with_header = client.post("/api/calendar/local/events", json=body, headers={"X-CSRF-Token": csrf})
    assert with_header.status_code == 200, with_header.text
    created = with_header.json()

    assert client.delete(f"/api/calendar/local/events/{created['id']}").status_code == 403
    assert (
        client.delete(
            f"/api/calendar/local/events/{created['id']}", headers={"X-CSRF-Token": csrf}
        ).status_code
        == 200
    )


def test_openapi_documents_the_new_operations(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    paths = client.get("/openapi.json").json()["paths"]

    assert {"get", "post"} <= set(paths["/api/calendar/local/events"])
    assert {"patch", "delete"} <= set(paths["/api/calendar/local/events/{event_id}"])
    assert "get" in paths["/api/calendar/combined"]
    # Legacy operations are untouched by this track.
    assert "get" in paths["/api/calendar/events"]
    assert "get" in paths["/api/calendar/google-events"]
    assert "post" in paths["/api/calendar/proposals"]
