"""Track D2-bearer-prep: Bearer usage audit, read-only report, cookie smoke script.

The audit is opt-in (``AUTH_BEARER_AUDIT=0`` by default) and must never store a token.
The report runs on a read-only database copy, and the repository smoke script
authenticates with the cookie session plus the double-submit CSRF header instead of
a Bearer token.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.routers import auth as auth_routes
from scripts import bearer_usage_report as usage_report
from scripts import smoke_approval_delete as smoke

BACKEND_ROOT = Path(__file__).resolve().parent
PASSWORD = "correct-horse-42"
FIXED_NOW = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "bearer-audit.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(auth_routes, "rate_limiter", auth_routes.SlidingWindowRateLimiter())
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "0")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "auto")
    monkeypatch.setenv("CORS_ORIGINS", "http://testserver")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    with TestClient(api.app, base_url="http://testserver") as test_client:
        yield test_client


def signup(client: TestClient, email: str = "bearer-audit@example.com") -> tuple[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return str(response.json()["user"]["id"]), str(response.json()["token"])


def bearer_events() -> list[dict]:
    with api.get_db() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT user_id, action, details_json, created_at FROM audit_log "
                "WHERE action='auth.bearer_used' ORDER BY created_at, id"
            )
        ]


def csrf_headers(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get("morrow_csrf", "")}


def test_audit_is_off_by_default_and_records_nothing(client: TestClient) -> None:
    user_id, token = signup(client)
    response = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json()["id"] == user_id
    assert bearer_events() == []


def test_audit_on_records_one_row_per_bearer_request_without_the_token(
    client: TestClient, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "1")
    caplog.set_level(logging.DEBUG)
    user_id, token = signup(client)

    response = client.get(
        "/api/me",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "SmokeKit/2.0 (+linux)"},
    )
    assert response.status_code == 200, response.text

    rows = bearer_events()
    assert len(rows) == 1
    details = json.loads(rows[0]["details_json"])
    assert details["user_agent"] == "SmokeKit/2.0 (+linux)"
    assert details["route"] == "/api/me"
    assert rows[0]["user_id"] == user_id
    assert set(details).issubset({"user_agent", "route", "user_id"})
    assert token not in rows[0]["details_json"]
    assert token not in caplog.text


def test_audit_ignores_cookie_authenticated_requests(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "1")
    signup(client)

    assert client.get("/api/me").status_code == 200
    connected = client.post("/api/integrations/demo-calendar/connect", headers=csrf_headers(client))
    assert connected.status_code == 200, connected.text

    assert bearer_events() == []


def test_audit_dedupes_same_user_and_user_agent_within_an_hour(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "1")
    _, token = signup(client)
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "DupClient/1.0"}

    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.get("/api/me", headers=headers).status_code == 200
    assert len(bearer_events()) == 1

    other_agent = {"Authorization": f"Bearer {token}", "User-Agent": "DupClient/2.0"}
    assert client.get("/api/me", headers=other_agent).status_code == 200
    assert len(bearer_events()) == 2

    _, second_token = signup(client, "bearer-audit-second@example.com")
    second_user = {"Authorization": f"Bearer {second_token}", "User-Agent": "DupClient/1.0"}
    assert client.get("/api/me", headers=second_user).status_code == 200
    assert len(bearer_events()) == 3

    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    with api.get_db() as conn:
        conn.execute("UPDATE audit_log SET created_at=? WHERE action='auth.bearer_used'", (two_hours_ago,))
    assert client.get("/api/me", headers=headers).status_code == 200
    assert len(bearer_events()) == 4


def test_audit_truncates_long_user_agent(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "1")
    _, token = signup(client)
    long_agent = "A" * 200

    response = client.get(
        "/api/me", headers={"Authorization": f"Bearer {token}", "User-Agent": long_agent}
    )
    assert response.status_code == 200, response.text

    details = json.loads(bearer_events()[0]["details_json"])
    assert details["user_agent"] == "A" * 120


def test_audit_failure_does_not_break_bearer_authentication(client: TestClient, monkeypatch, caplog) -> None:
    monkeypatch.setenv("AUTH_BEARER_AUDIT", "1")
    _, token = signup(client)
    with api.get_db() as conn:
        conn.execute("DROP TABLE audit_log")

    caplog.set_level(logging.WARNING)
    response = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert "bearer audit was skipped" in caplog.text
    assert token not in caplog.text


def make_audit_copy(path: Path, rows: list[tuple[str, str, str, str]]) -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE audit_log (id TEXT PRIMARY KEY, user_id TEXT, action TEXT, "
            "details_json TEXT, created_at TEXT)"
        )
        for index, (user_id, user_agent, route, created_at) in enumerate(rows):
            conn.execute(
                "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
                (
                    f"audit-{index}",
                    user_id,
                    usage_report.ACTION,
                    json.dumps({"user_agent": user_agent, "route": route, "user_id": user_id}),
                    created_at,
                ),
            )
    return path


def test_report_calls_zero_usage_a_retirement_candidate(tmp_path: Path) -> None:
    copy = make_audit_copy(tmp_path / "zero.sqlite3", [])
    with sqlite3.connect(copy) as conn:
        conn.execute(
            "INSERT INTO audit_log VALUES('other', 'user-0001', 'auth.login', '{}', "
            "'2026-12-08T10:00:00+00:00')"
        )

    report = usage_report.build_report(copy, days=7, now=FIXED_NOW)
    assert report["total"] == 0
    assert report["status"] == "PASS"
    assert "끄기 후보" in report["summary"]
    assert report["readiness_line"].startswith("AUTH_BEARER_AUDIT 사용량 PASS")
    text = usage_report.render_text(report)
    assert "끄기 후보" in text
    json.dumps(report, ensure_ascii=False)


def test_report_lists_clients_to_migrate_with_truncated_user_ids(tmp_path: Path) -> None:
    copy = make_audit_copy(
        tmp_path / "usage.sqlite3",
        [
            ("11111111-aaaa-bbbb", "Legacy/1.0", "/api/chat", "2026-12-08T10:00:00+00:00"),
            ("11111111-aaaa-bbbb", "Legacy/1.0", "/api/chat", "2026-12-08T11:00:00+00:00"),
            ("22222222-cccc-dddd", "Script/2.0", "/api/approvals", "2026-12-08T12:00:00+00:00"),
            ("33333333-eeee-ffff", "Old/1.0", "/api/me", "2026-11-01T09:00:00+00:00"),
        ],
    )

    report = usage_report.build_report(copy, days=7, now=FIXED_NOW)
    assert report["total"] == 3
    assert report["status"] == "WARN"
    assert report["readiness_line"].startswith("AUTH_BEARER_AUDIT 사용량 WARN")
    assert "이전이 필요한 클라이언트 2개" in report["summary"]
    assert {client["user_id_prefix"] for client in report["clients"]} == {"11111111", "22222222"}
    assert all(len(client["user_id_prefix"]) == 8 for client in report["clients"])
    assert report["by_day"][0] == {
        "date": "2026-12-08",
        "user_agent": "Legacy/1.0",
        "route": "/api/chat",
        "count": 2,
    }

    text = usage_report.render_text(report)
    assert "이전이 필요한 클라이언트" in text
    assert "11111111-aaaa-bbbb" not in text
    assert "11111111" in text

    json.dumps(report, ensure_ascii=False)


def test_report_copy_is_read_only(tmp_path: Path) -> None:
    copy = make_audit_copy(tmp_path / "readonly.sqlite3", [])
    connection = usage_report.open_snapshot_readonly(copy)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO audit_log VALUES('x', 'user', 'auth.bearer_used', '{}', '2026-12-08')"
            )
    finally:
        connection.close()


def test_report_cli_outputs_json_and_rejects_a_missing_copy(tmp_path: Path) -> None:
    copy = make_audit_copy(
        tmp_path / "cli.sqlite3",
        [("99999999-0000", "Legacy/1.0", "/api/chat", "2026-12-08T10:00:00+00:00")],
    )
    completed = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "scripts" / "bearer_usage_report.py"), "--db-copy", str(copy), "--days", "7", "--json"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] == "WARN"
    assert payload["clients"][0]["user_id_prefix"] == "99999999"

    missing = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "scripts" / "bearer_usage_report.py"), "--db-copy", str(tmp_path / "nope.sqlite3")],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert missing.returncode == 2
    assert "오류" in missing.stderr


def test_smoke_script_live_path_uses_cookie_session_and_csrf(monkeypatch) -> None:
    csrf_value = "csrf-value-for-smoke"
    session_value = "session-value-for-smoke"
    writes: list[str] = []
    authorizations: list[str] = []
    state = {"deleted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        authorizations.append(request.headers.get("authorization", ""))
        if path == "/api/auth/login":
            body = json.loads(request.content)
            assert body["email"] == "smoke@example.com"
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", f"{smoke.SESSION_COOKIE_NAME}={session_value}; Path=/; HttpOnly; SameSite=Lax"),
                    ("set-cookie", f"{smoke.CSRF_COOKIE_NAME}={csrf_value}; Path=/; SameSite=Lax"),
                ],
                json={"token": "legacy-token-not-used", "user": {"id": "u-smoke"}},
                request=request,
            )
        session_cookie = f"{smoke.SESSION_COOKIE_NAME}={session_value}"
        if session_cookie not in request.headers.get("cookie", ""):
            return httpx.Response(401, json={"detail": "로그인이 필요합니다."}, request=request)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get(smoke.CSRF_HEADER_NAME) != csrf_value:
                return httpx.Response(403, json={"detail": "CSRF"}, request=request)
            writes.append(path)
        if path == "/api/me":
            return httpx.Response(200, json={"id": "u-smoke", "email": "smoke@example.com"}, request=request)
        if path == "/api/integrations":
            return httpx.Response(
                200,
                json=[{"provider": "demo-calendar", "is_demo": True, "connected": False}],
                request=request,
            )
        if path == "/api/integrations/demo-calendar/connect":
            return httpx.Response(200, json={"provider": "demo-calendar"}, request=request)
        if path == "/api/chat/send":
            return httpx.Response(200, json={"conversation_id": "conv-smoke"}, request=request)
        if path == "/api/approvals":
            items = [] if state["deleted"] else [
                {
                    "id": "approval-smoke",
                    "conversation_id": "conv-smoke",
                    "kind": "calendar.create",
                    "status": "pending",
                    "payload": {"provider": "demo-calendar"},
                }
            ]
            return httpx.Response(200, json=items, request=request)
        if path == "/api/conversations/conv-smoke":
            state["deleted"] = True
            return httpx.Response(200, json={"status": "deleted"}, request=request)
        return httpx.Response(404, json={"detail": "not found"}, request=request)

    transport = httpx.MockTransport(handler)
    smoke._run_local_instance("http://127.0.0.1:8123", "smoke@example.com", PASSWORD, transport=transport)

    assert writes == [
        "/api/integrations/demo-calendar/connect",
        "/api/chat/send",
        "/api/conversations/conv-smoke",
    ]
    assert all(value == "" for value in authorizations)


def test_smoke_script_dry_run_uses_cookie_and_csrf() -> None:
    completed = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "scripts" / "smoke_approval_delete.py"), "--dry-run"],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "세션 쿠키 + CSRF" in completed.stdout
    assert "외부 API 호출 | 없음" in completed.stdout
    assert "Bearer 허용 끔" in completed.stdout

    rejected = subprocess.run(
        [
            sys.executable,
            str(BACKEND_ROOT / "scripts" / "smoke_approval_delete.py"),
            "--base-url",
            "http://127.0.0.1:8123",
            "--allow-local-test-instance",
        ],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, "MORROW_SMOKE_EMAIL": "", "MORROW_SMOKE_PASSWORD": ""},
    )
    assert rejected.returncode != 0
    assert "MORROW_SMOKE_EMAIL" in rejected.stderr
    assert PASSWORD not in rejected.stderr
