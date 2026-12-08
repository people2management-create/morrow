import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.routers import auth as auth_routes


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


@pytest.fixture

def clock():
    return FakeClock()


@pytest.fixture

def client(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "auth-hardening.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(
        auth_routes,
        "rate_limiter",
        auth_routes.SlidingWindowRateLimiter(clock=clock),
    )
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("AUTH_TRUST_PROXY", "0")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    with TestClient(api.app) as test_client:
        yield test_client


def signup(client, email="owner@example.com", password="correct-horse-42", invite_code=None):
    body = {"email": email, "password": password}
    if invite_code is not None:
        body["invite_code"] = invite_code
    response = client.post("/api/auth/signup", json=body)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def login(client, email, password):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_legacy_mixed_case_email_can_login_without_allowing_duplicate_signup(client):
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("legacy-user", "Legacy@Example.com", auth_routes.password_hash("correct-horse-42"), "2025-01-01T00:00:00+00:00"),
        )

    authenticated = login(client, "legacy@example.com", "correct-horse-42")
    assert authenticated.status_code == 200
    duplicate = client.post(
        "/api/auth/signup",
        json={"email": "legacy@example.com", "password": "another-password-98"},
    )
    assert duplicate.status_code == 409


def test_login_sixth_failure_is_limited_and_lock_expires(client, clock):
    signup(client, "limit@example.com")

    for _ in range(5):
        assert login(client, "limit@example.com", "wrong-password").status_code == 401

    limited = login(client, "limit@example.com", "wrong-password")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "900"
    assert "email" not in limited.json()["detail"].lower()

    clock.advance(901)
    assert login(client, "limit@example.com", "correct-horse-42").status_code == 200


def test_successful_login_clears_failure_counter(client):
    signup(client, "clear@example.com")
    assert login(client, "clear@example.com", "wrong-password").status_code == 401
    assert login(client, "clear@example.com", "correct-horse-42").status_code == 200

    for _ in range(5):
        assert login(client, "clear@example.com", "wrong-password").status_code == 401
    assert login(client, "clear@example.com", "wrong-password").status_code == 429


def test_rate_limiter_is_keyed_by_ip_and_normalized_email_and_uses_only_trusted_proxy(client, monkeypatch):
    request = type("RequestStub", (), {})()
    request.client = type("ClientStub", (), {"host": "192.0.2.10"})()
    request.headers = {"x-forwarded-for": "198.51.100.20, 192.0.2.10"}

    monkeypatch.setenv("AUTH_TRUST_PROXY", "0")
    direct_key = auth_routes._rate_key(request, "User@Example.com")
    assert direct_key == "192.0.2.10|user@example.com"

    monkeypatch.setenv("AUTH_TRUST_PROXY", "1")
    monkeypatch.setenv("AUTH_TRUSTED_PROXY_HOPS", "2")
    proxy_key = auth_routes._rate_key(request, "User@Example.com")
    assert proxy_key == "198.51.100.20|user@example.com"
    assert proxy_key != auth_routes._rate_key(request, "other@example.com")


def test_closed_signup_returns_forbidden(client, monkeypatch):
    monkeypatch.setenv("SIGNUP_MODE", "closed")
    response = client.post(
        "/api/auth/signup",
        json={"email": "closed@example.com", "password": "correct-horse-42"},
    )
    assert response.status_code == 403
    assert "가입" in response.json()["detail"]


def test_signup_failures_are_rate_limited(client, monkeypatch):
    monkeypatch.setenv("SIGNUP_MODE", "invite")
    request_body = {"email": "invite-limit@example.com", "password": "correct-horse-42"}
    for _ in range(5):
        assert client.post("/api/auth/signup", json=request_body).status_code == 403
    limited = client.post("/api/auth/signup", json=request_body)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "900"


def test_invites_are_admin_only_hashed_expiring_one_time_and_usable(client, monkeypatch):
    admin_headers = signup(client, "admin@example.com")
    user_headers = signup(client, "user@example.com")
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("UPDATE users SET role='admin' WHERE email=?", ("admin@example.com",))

    monkeypatch.setenv("SIGNUP_MODE", "invite")
    assert client.post("/api/admin/invites", headers=user_headers, json={}).status_code == 403
    issued = client.post("/api/admin/invites", headers=admin_headers, json={"expires_in_seconds": 600})
    assert issued.status_code == 201
    code = issued.json()["code"]

    with sqlite3.connect(config.DB_PATH) as conn:
        stored_hash = conn.execute(
            "SELECT code_hash FROM signup_invites WHERE created_by=(SELECT id FROM users WHERE email=?)",
            ("admin@example.com",),
        ).fetchone()[0]
    assert stored_hash == hashlib.sha256(code.encode()).hexdigest()
    assert stored_hash != code

    missing = client.post(
        "/api/auth/signup",
        json={"email": "missing@example.com", "password": "correct-horse-42"},
    )
    assert missing.status_code == 403

    expired = client.post("/api/admin/invites", headers=admin_headers, json={"expires_in_seconds": 60})
    assert expired.status_code == 201
    expired_hash = hashlib.sha256(expired.json()["code"].encode()).hexdigest()
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute(
            "UPDATE signup_invites SET expires_at=? WHERE code_hash=?",
            ("2000-01-01T00:00:00+00:00", expired_hash),
        )
    expired_signup = client.post(
        "/api/auth/signup",
        json={
            "email": "expired@example.com",
            "password": "correct-horse-42",
            "invite_code": expired.json()["code"],
        },
    )
    assert expired_signup.status_code == 403

    accepted = client.post(
        "/api/auth/signup",
        json={"email": "invited@example.com", "password": "correct-horse-42", "invite_code": code},
    )
    assert accepted.status_code == 200
    reused = client.post(
        "/api/auth/signup",
        json={"email": "reused@example.com", "password": "correct-horse-42", "invite_code": code},
    )
    assert reused.status_code == 403


def test_password_change_revokes_other_sessions_and_logout_all_revokes_everything(client):
    first_headers = signup(client, "sessions@example.com")
    second = login(client, "sessions@example.com", "correct-horse-42")
    assert second.status_code == 200
    second_headers = {"Authorization": f"Bearer {second.json()['token']}"}

    changed = client.post(
        "/api/auth/password",
        headers=first_headers,
        json={"current_password": "correct-horse-42", "new_password": "new-password-987"},
    )
    assert changed.status_code == 200
    assert client.get("/api/me", headers=first_headers).status_code == 200
    assert client.get("/api/me", headers=second_headers).status_code == 401
    assert login(client, "sessions@example.com", "correct-horse-42").status_code == 401

    new_session = login(client, "sessions@example.com", "new-password-987")
    assert new_session.status_code == 200
    new_headers = {"Authorization": f"Bearer {new_session.json()['token']}"}
    all_logged_out = client.post("/api/auth/logout-all", headers=first_headers)
    assert all_logged_out.status_code == 200
    assert all_logged_out.json()["revoked_sessions"] == 2
    assert client.get("/api/me", headers=first_headers).status_code == 401
    assert client.get("/api/me", headers=new_headers).status_code == 401

    with sqlite3.connect(config.DB_PATH) as conn:
        actions = {row[0] for row in conn.execute("SELECT action FROM audit_log")}
    assert "auth.password_changed" in actions
    assert "auth.logout_all" in actions


def test_security_headers_keep_bearer_api_and_sse_working(client, monkeypatch):
    headers = signup(client, "headers@example.com")
    monkeypatch.setattr(api, "stream_model", lambda messages, image_paths=None: iter(["hello"]))

    me = client.get("/api/me", headers=headers)
    assert me.status_code == 200
    assert me.headers["x-content-type-options"] == "nosniff"
    assert me.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert me.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in me.headers["content-security-policy"]

    stream = client.post("/api/chat/stream", headers=headers, json={"content": "hi"})
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert stream.headers["cache-control"] == "no-cache, no-transform"
    assert stream.headers["connection"] == "keep-alive"
    assert stream.headers["x-accel-buffering"] == "no"
    assert stream.headers["x-content-type-options"] == "nosniff"
    assert "event: done" in stream.text


def test_bearer_auth_remains_enabled_by_default(client, monkeypatch):
    monkeypatch.delenv("AUTH_ALLOW_BEARER", raising=False)
    headers = signup(client, "bearer@example.com")
    assert client.get("/api/me", headers=headers).status_code == 200
