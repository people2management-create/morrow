from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.routers import auth as auth_routes


@pytest.fixture

def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "auth-cookie-csrf.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(auth_routes, "rate_limiter", auth_routes.SlidingWindowRateLimiter())
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "auto")
    monkeypatch.setenv("CORS_ORIGINS", "http://testserver")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    with TestClient(api.app, base_url="http://testserver") as test_client:
        yield test_client


def signup(client: TestClient, email: str = "cookie@example.com"):
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return response


def parse_set_cookies(response) -> SimpleCookie:
    parsed = SimpleCookie()
    for value in response.headers.get_list("set-cookie"):
        parsed.load(value)
    return parsed


def csrf_headers(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get("morrow_csrf", "")}


def test_signup_and_login_issue_http_only_session_and_double_submit_csrf_cookies(client):
    created = signup(client)
    cookies = parse_set_cookies(created)
    session = cookies["morrow_session"]
    csrf = cookies["morrow_csrf"]

    assert session.value == created.json()["token"]
    assert session["httponly"]
    assert session["samesite"].lower() == "lax"
    assert session["path"] == "/"
    assert not session["secure"]  # auto is off for local HTTP
    assert not csrf["httponly"]
    assert csrf["samesite"].lower() == "lax"
    assert csrf["path"] == "/"
    assert csrf.value

    token_hash = hashlib.sha256(session.value.encode()).hexdigest()
    with sqlite3.connect(config.DB_PATH) as conn:
        stored_expiry = conn.execute("SELECT expires_at FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0]
    cookie_expiry = parsedate_to_datetime(session["expires"])
    db_expiry = datetime.fromisoformat(stored_expiry)
    assert abs((cookie_expiry - db_expiry).total_seconds()) <= 1

    logged_in = client.post("/api/auth/login", json={"email": "cookie@example.com", "password": "correct-horse-42"})
    assert logged_in.status_code == 200
    login_cookies = parse_set_cookies(logged_in)
    assert login_cookies["morrow_session"]["httponly"]
    assert login_cookies["morrow_csrf"].value
    assert login_cookies["morrow_csrf"].value != csrf.value


def test_cookie_auth_requires_matching_csrf_only_for_mutating_requests(client):
    signup(client)
    assert client.get("/api/me").status_code == 200

    missing = client.post("/api/memories", json={"content": "반드시 보호"})
    assert missing.status_code == 403
    mismatch = client.post(
        "/api/memories",
        headers={"X-CSRF-Token": "wrong-token"},
        json={"content": "잘못된 토큰"},
    )
    assert mismatch.status_code == 403
    bearer_with_cookie = client.post(
        "/api/memories",
        headers={"Authorization": f"Bearer {client.cookies.get('morrow_session')}", "X-CSRF-Token": "wrong-token"},
        json={"content": "명시적 Bearer 호환 경로"},
    )
    assert bearer_with_cookie.status_code == 200

    accepted = client.post("/api/memories", headers=csrf_headers(client), json={"content": "정상 토큰"})
    assert accepted.status_code == 200, accepted.text
    assert client.get("/api/me").status_code == 200


def test_explicit_bearer_remains_a_csrf_exempt_compatibility_path(client):
    created = signup(client)
    # Simulate an older non-cookie client that only sends Authorization.
    client.cookies.clear()
    bearer = {"Authorization": f"Bearer {created.json()['token']}"}
    response = client.post("/api/memories", headers=bearer, json={"content": "Bearer 호환"})
    assert response.status_code == 200, response.text


def test_cookie_is_primary_when_valid_csrf_is_present_even_with_bearer_header(client):
    owner = signup(client, "owner@example.com")
    owner_id = owner.json()["user"]["id"]
    other_client = TestClient(api.app, base_url="http://testserver")
    try:
        other = signup(other_client, "other@example.com")
        response = client.post(
            "/api/memories",
            headers={**csrf_headers(client), "Authorization": f"Bearer {other.json()['token']}"},
            json={"content": "쿠키 사용"},
        )
        assert response.status_code == 200
        with sqlite3.connect(config.DB_PATH) as conn:
            saved_owner = conn.execute("SELECT user_id FROM memories WHERE id=?", (response.json()["id"],)).fetchone()[0]
        assert saved_owner == owner_id
    finally:
        other_client.close()


def test_bearer_can_be_disabled_without_disabling_cookie_auth(client, monkeypatch):
    created = signup(client)
    bearer = {"Authorization": f"Bearer {created.json()['token']}"}
    client.cookies.clear()
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "0")
    assert client.get("/api/me", headers=bearer).status_code == 401
    client.cookies.set("morrow_session", created.json()["token"], path="/")
    assert client.get("/api/me").status_code == 200


def test_auto_secure_uses_forwarded_proto_and_origin_mismatch_only_warns(client, caplog):
    created = client.post(
        "/api/auth/signup",
        headers={"X-Forwarded-Proto": "https"},
        json={"email": "proxy@example.com", "password": "correct-horse-42"},
    )
    assert created.status_code == 200
    assert parse_set_cookies(created)["morrow_session"]["secure"]

    # The secure cookie is correctly not sent back over this HTTP test client.
    client.cookies.clear()
    signup(client, "origin@example.com")
    response = client.post(
        "/api/memories",
        headers={**csrf_headers(client), "Origin": "https://unlisted.example"},
        json={"content": "Origin은 경고만"},
    )
    assert response.status_code == 200
    assert "unconfigured Origin" in caplog.text


def test_auth_cookie_secure_can_be_forced_off_or_on(client, monkeypatch):
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "1")
    secure = client.post(
        "/api/auth/signup",
        json={"email": "secure@example.com", "password": "correct-horse-42"},
    )
    assert secure.status_code == 200
    assert parse_set_cookies(secure)["morrow_session"]["secure"]

    monkeypatch.setenv("AUTH_COOKIE_SECURE", "0")
    plain = client.post(
        "/api/auth/signup",
        json={"email": "plain@example.com", "password": "correct-horse-42"},
    )
    assert plain.status_code == 200
    assert not parse_set_cookies(plain)["morrow_session"]["secure"]


def test_logout_clears_both_cookies_and_revokes_cookie_session(client):
    signup(client)
    response = client.post("/api/auth/logout", headers=csrf_headers(client))
    assert response.status_code == 200, response.text
    clear_headers = response.headers.get_list("set-cookie")
    assert any("morrow_session=" in value and "Max-Age=0" in value for value in clear_headers)
    assert any("morrow_csrf=" in value and "Max-Age=0" in value for value in clear_headers)
    assert client.get("/api/me").status_code == 401


def test_expired_cookie_session_is_rejected(client):
    created = signup(client)
    token_hash = hashlib.sha256(created.json()["token"].encode()).hexdigest()
    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", (expired_at, token_hash))
    assert client.get("/api/me").status_code == 401


def test_cors_allows_credentials_and_csrf_header(client):
    response = client.options(
        "/api/memories",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-csrf-token",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "x-csrf-token" in response.headers["access-control-allow-headers"].lower()
