"""D12: calendar tool paging and the always-available morrow calendar.

Every Google call is a fake (``httpx.MockTransport``-style handler), so no real API is used.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db
from app.routers import calendar as calendar_routes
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


def _signup(client: TestClient, email: str = "d12-calendar@example.com") -> tuple[dict[str, str], str]:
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


def _insert_events(user_id: str, count: int, *, base: datetime, minutes: int = 30) -> None:
    with get_db() as conn:
        for index in range(count):
            starts_at = (base + timedelta(minutes=minutes * index)).isoformat(timespec="minutes")
            ends_at = (base + timedelta(minutes=minutes * index + 15)).isoformat(timespec="minutes")
            conn.execute(
                "INSERT INTO calendar_events(id,user_id,title,starts_at,ends_at,notes,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (f"event-{index:03d}", user_id, f"합성 일정 {index}", starts_at, ends_at, "", "2027-01-01T00:00:00+00:00"),
            )


def _run(name: str, user_id: str, args: dict):
    tool = build_registry().get(name)
    return tool.run(ToolContext(user_id=user_id), tool.validate_args(args))


def _propose(user_id: str, args: dict):
    tool = build_registry().get("calendar_propose_event")
    return tool.request_approval(ToolContext(user_id=user_id), tool.validate_args(args))


def _google_event(event_id: str, start: str, end: str) -> dict:
    return {
        "id": event_id,
        "summary": f"합성 Google 일정 {event_id}",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
    }


class FakeGoogle:
    """Return the queued pages in order and remember every request."""

    def __init__(self, pages: list[dict]) -> None:
        self.pages = pages
        self.calls: list[dict] = []

    def __call__(self, user_id: str, method: str, path: str, *, params=None, body=None) -> httpx.Response:
        self.calls.append({"user_id": user_id, "method": method, "path": path, "params": dict(params or {}), "body": body})
        payload = self.pages[min(len(self.calls) - 1, len(self.pages) - 1)]
        return httpx.Response(200, json=payload, request=httpx.Request("GET", "https://example.test/calendar"))


def test_google_pages_are_merged_up_to_five_pages(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client)
    _connect_google(user_id)
    fake = FakeGoogle(
        [
            {
                "items": [
                    _google_event("page1-a", "2027-02-01T10:00:00+09:00", "2027-02-01T11:00:00+09:00"),
                    _google_event("page1-b", "2027-02-01T12:00:00+09:00", "2027-02-01T13:00:00+09:00"),
                ],
                "nextPageToken": "token-2",
            },
            {
                "items": [
                    _google_event("page2-a", "2027-02-02T10:00:00+09:00", "2027-02-02T11:00:00+09:00"),
                ]
            },
        ]
    )
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {
            "provider": "google-calendar",
            "start_at": "2027-02-01T00:00:00+09:00",
            "end_at": "2027-02-03T00:00:00+09:00",
        },
    )

    assert result.ok is True
    assert [event["id"] for event in result.content["events"]] == ["page1-a", "page1-b", "page2-a"]
    assert result.content["truncated"] is False
    assert result.summary == "3개 일정을 조회했습니다."
    assert len(fake.calls) == 2
    assert fake.calls[0]["params"]["maxResults"] == 50
    assert "pageToken" not in fake.calls[0]["params"]
    assert fake.calls[1]["params"]["pageToken"] == "token-2"


def test_google_page_cap_reports_truncated(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-cap@example.com")
    _connect_google(user_id)
    page = {
        "items": [
            _google_event(
                f"cap-{index:03d}",
                f"2027-03-01T{(index // 2) % 24:02d}:{(index % 2) * 30:02d}:00+09:00",
                f"2027-03-01T{(index // 2) % 24:02d}:{((index % 2) * 30) + 15:02d}:00+09:00",
            )
            for index in range(50)
        ],
        "nextPageToken": "more",
    }
    fake = FakeGoogle([page])
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {
            "provider": "google-calendar",
            "start_at": "2027-03-01T00:00:00+09:00",
            "end_at": "2027-03-05T00:00:00+09:00",
        },
    )

    assert result.ok is True
    assert len(fake.calls) == 5
    assert result.content["count"] == 250
    assert result.content["truncated"] is True
    assert result.summary == "250개 이상, 일부만 표시했습니다."


def test_single_google_page_is_unchanged(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-single@example.com")
    _connect_google(user_id)
    fake = FakeGoogle(
        [{"items": [_google_event("only", "2027-04-01T10:00:00+09:00", "2027-04-01T11:00:00+09:00")]}]
    )
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {
            "provider": "google-calendar",
            "start_at": "2027-04-01T00:00:00+09:00",
            "end_at": "2027-04-02T00:00:00+09:00",
        },
    )

    assert result.ok is True
    assert len(fake.calls) == 1
    assert result.content["events"][0]["id"] == "only"
    assert result.content["truncated"] is False


def test_own_calendar_fifty_event_limit_reports_truncated(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-local-cap@example.com")
    _insert_events(user_id, 51, base=datetime(2027, 5, 1, tzinfo=timezone.utc), minutes=10)

    fake = FakeGoogle([{"items": []}])
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {
            "start_at": "2027-05-01T00:00:00+00:00",
            "end_at": "2027-05-02T00:00:00+00:00",
        },
    )

    assert result.ok is True
    assert result.content["provider"] == "auto"
    assert result.content["google_status"] == "disconnected"
    assert len(result.content["events"]) == 50
    assert result.content["truncated"] is True
    assert result.summary == "50개 이상, 일부만 표시했습니다."
    assert fake.calls == []


def test_own_calendar_is_read_without_any_connection(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-local-only@example.com")
    _insert_events(user_id, 2, base=datetime(2027, 6, 1, tzinfo=timezone.utc))

    fake = FakeGoogle([{"items": []}])
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {"start_at": "2027-06-01T00:00:00+00:00", "end_at": "2027-06-02T00:00:00+00:00"},
    )

    assert result.ok is True
    assert result.untrusted is True
    assert [event["source"] for event in result.content["events"]] == ["local", "local"]
    assert "연결된 캘린더가 없습니다" not in result.summary
    assert fake.calls == []


def test_own_calendar_proposal_is_created_after_approval(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    headers, user_id = _signup(client, "d12-propose@example.com")

    fake = FakeGoogle([{"items": []}])
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    pending = _propose(
        user_id,
        {
            "title": "합성 자체 일정",
            "starts_at": "2027-07-01T10:00:00+09:00",
            "ends_at": "2027-07-01T11:00:00+09:00",
        },
    )
    assert pending.ok is True
    assert pending.approval_id
    assert pending.content["kind"] == "calendar.create"

    approvals = client.get("/api/approvals", headers=headers).json()
    assert len(approvals) == 1
    assert approvals[0]["payload"]["provider"] == "local"
    assert approvals[0]["payload"]["destination"] == "morrow 자체 캘린더"

    approved = client.post(f"/api/approvals/{pending.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert "자체 캘린더" in approved.json()["result"]["message"]

    listed = _run(
        "calendar_list_events",
        user_id,
        {"start_at": "2027-07-01T00:00:00+09:00", "end_at": "2027-07-02T00:00:00+09:00"},
    )
    assert [event["title"] for event in listed.content["events"]] == ["합성 자체 일정"]
    assert fake.calls == []


def test_google_is_overlaid_on_the_own_calendar_in_auto_mode(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-overlay@example.com")
    _connect_google(user_id)
    _insert_events(user_id, 1, base=datetime(2027, 8, 1, tzinfo=timezone.utc))
    fake = FakeGoogle(
        [{"items": [_google_event("google-1", "2027-08-01T12:00:00+09:00", "2027-08-01T13:00:00+09:00")]}]
    )
    monkeypatch.setattr(calendar_routes, "google_calendar_request", fake)

    result = _run(
        "calendar_list_events",
        user_id,
        {"start_at": "2027-08-01T00:00:00+09:00", "end_at": "2027-08-02T00:00:00+09:00"},
    )

    assert result.ok is True
    assert result.content["google_status"] == "connected"
    assert {event["source"] for event in result.content["events"]} == {"local", "google"}
    assert len(fake.calls) == 1


def test_google_error_keeps_the_own_calendar_events(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-google-error@example.com")
    _connect_google(user_id)
    _insert_events(user_id, 1, base=datetime(2027, 9, 1, tzinfo=timezone.utc))

    def failing(user_id: str, method: str, path: str, *, params=None, body=None) -> httpx.Response:
        raise httpx.ConnectError("synthetic network failure")

    monkeypatch.setattr(calendar_routes, "google_calendar_request", failing)

    result = _run(
        "calendar_list_events",
        user_id,
        {"start_at": "2027-09-01T00:00:00+00:00", "end_at": "2027-09-02T00:00:00+00:00"},
    )

    assert result.ok is True
    assert result.content["google_status"] == "error"
    assert [event["source"] for event in result.content["events"]] == ["local"]
    assert "Google 일정은 불러오지 못했습니다" in result.summary


def test_calendar_range_limit_is_kept(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, user_id = _signup(client, "d12-range@example.com")

    result = _run(
        "calendar_list_events",
        user_id,
        {"start_at": "2027-01-01T00:00:00+00:00", "end_at": "2027-04-02T00:00:00+00:00"},
    )

    assert result.ok is False
    assert "90일" in result.summary


def test_user_isolation_for_the_own_calendar(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    _, first_user = _signup(client, "d12-first@example.com")
    _, second_user = _signup(client, "d12-second@example.com")
    _insert_events(first_user, 1, base=datetime(2027, 10, 1, tzinfo=timezone.utc))

    result = _run(
        "calendar_list_events",
        second_user,
        {"start_at": "2027-10-01T00:00:00+00:00", "end_at": "2027-10-02T00:00:00+00:00"},
    )

    assert result.ok is True
    assert result.content["events"] == []
