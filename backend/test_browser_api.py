from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import browser_session
from app.services.browser_session import MemoryBrowserDriver, SESSIONS

PASSWORD = "correct-horse-battery"
PAGES = {
    "https://example.com/login": {
        "title": "로그인",
        "text": "아이디와 비밀번호를 입력하세요.",
        "elements": [{"role": "button", "name": "로그인", "tag": "button"}],
    },
}


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "browser_api.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


@pytest.fixture
def enabled_client(tmp_path, monkeypatch):
    monkeypatch.setenv("BROWSER_ENABLED", "1")
    monkeypatch.setenv("BROWSER_DRIVER", "memory")
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(SESSIONS, "_driver_factory", lambda: MemoryBrowserDriver(PAGES))
    monkeypatch.setattr(browser_session, "_resolve_host_ips", lambda host: ["93.184.216.34"])
    SESSIONS.reset()
    instance = make_client(tmp_path, monkeypatch)
    yield instance
    SESSIONS.reset()


def signup(client: TestClient, email: str = "api@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_browser_api_is_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("BROWSER_ENABLED", raising=False)
    client = make_client(tmp_path, monkeypatch)
    headers = signup(client)

    status = client.get("/api/browser/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["enabled"] is False
    assert client.get("/api/browser/sessions", headers=headers).status_code == 404
    assert client.post("/api/browser/sessions", json={"url": "https://example.com/"}, headers=headers).status_code == 404


def test_session_lifecycle_over_the_api(enabled_client):
    client = enabled_client
    headers = signup(client)

    opened = client.post("/api/browser/sessions", json={"url": "https://example.com/login"}, headers=headers)
    assert opened.status_code == 200, opened.text
    session_id = opened.json()["session_id"]
    assert opened.json()["status"] == "active"

    listed = client.get("/api/browser/sessions", headers=headers)
    assert [item["session_id"] for item in listed.json()] == [session_id]
    assert client.get(f"/api/browser/sessions/{session_id}", headers=headers).json()["title"] == "로그인"

    snapshot = client.get(f"/api/browser/sessions/{session_id}/snapshot", headers=headers)
    assert snapshot.status_code == 200
    assert snapshot.json()["text"].startswith("아이디와")

    closed = client.post(f"/api/browser/sessions/{session_id}/close", headers=headers)
    assert closed.status_code == 200
    assert client.get(f"/api/browser/sessions/{session_id}", headers=headers).status_code == 404


def test_blocked_urls_are_rejected_with_400(enabled_client):
    client = enabled_client
    headers = signup(client)
    for url in ("http://127.0.0.1/admin", "javascript:alert(1)", "http://169.254.169.254/latest/meta-data/"):
        response = client.post("/api/browser/sessions", json={"url": url}, headers=headers)
        assert response.status_code == 400, (url, response.text)


def test_sessions_are_private_to_their_owner(enabled_client):
    client = enabled_client
    owner = signup(client, "owner@example.com")
    other = signup(client, "other@example.com")
    session_id = client.post("/api/browser/sessions", json={"url": "https://example.com/login"}, headers=owner).json()["session_id"]

    for response in (
        client.get(f"/api/browser/sessions/{session_id}", headers=other),
        client.get(f"/api/browser/sessions/{session_id}/snapshot", headers=other),
        client.post(f"/api/browser/sessions/{session_id}/close", headers=other),
    ):
        assert response.status_code == 404


def test_session_limit_is_reported_as_a_conflict(enabled_client):
    client = enabled_client
    headers = signup(client)
    for _ in range(3):
        assert client.post("/api/browser/sessions", json={"url": "https://example.com/login"}, headers=headers).status_code == 200
    over = client.post("/api/browser/sessions", json={"url": "https://example.com/login"}, headers=headers)
    assert over.status_code == 409

    other_headers = signup(client, "second@example.com")
    assert client.post("/api/browser/sessions", json={"url": "https://example.com/login"}, headers=other_headers).status_code == 200


def test_vault_api_round_trip_returns_metadata_only(enabled_client):
    client = enabled_client
    headers = signup(client)

    created = client.post(
        "/api/vault/logins",
        json={"site": "https://example.com/login", "username": "me@example.com", "password": PASSWORD, "label": "테스트"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    login = created.json()
    assert login["site"] == "example.com"
    assert PASSWORD not in created.text

    duplicate = client.post(
        "/api/vault/logins",
        json={"site": "example.com", "username": "me@example.com", "password": "another"},
        headers=headers,
    )
    assert duplicate.status_code == 409

    listed = client.get("/api/vault/logins", headers=headers)
    assert [item["id"] for item in listed.json()] == [login["id"]]
    assert PASSWORD not in listed.text

    updated = client.patch(f"/api/vault/logins/{login['id']}", json={"password": "new-secret-9"}, headers=headers)
    assert updated.status_code == 200
    assert "new-secret-9" not in updated.text

    status = client.get("/api/vault/status", headers=headers).json()
    assert status == {"configured": True, "logins": 1, "cards": 0}

    deleted = client.delete(f"/api/vault/logins/{login['id']}", headers=headers)
    assert deleted.status_code == 200
    assert client.get("/api/vault/logins", headers=headers).json() == []


def test_vault_without_a_key_fails_closed(enabled_client, monkeypatch):
    client = enabled_client
    headers = signup(client)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY")

    response = client.post(
        "/api/vault/logins", json={"site": "example.com", "username": "me", "password": "pw"}, headers=headers,
    )
    # Without a key the vault does not exist at all (no metadata either).
    assert response.status_code == 404
    assert client.get("/api/vault/status", headers=headers).status_code == 404
    assert client.get("/api/vault/logins", headers=headers).status_code == 404
    assert client.get("/api/vault/cards", headers=headers).status_code == 404
    # The service layer still fails closed if called directly without a key.
    from app.services import vault as vault_service

    with pytest.raises(HTTPException) as excinfo:
        vault_service.add_login("nobody", site="example.com", username="me", password="pw")
    assert excinfo.value.status_code == 503


def test_card_api_validates_and_returns_metadata(enabled_client):
    client = enabled_client
    headers = signup(client)

    # A full number or a CVC is refused outright: the vault stores metadata only.
    pan = client.post(
        "/api/vault/cards",
        json={"number": "4111111111111112", "cvc": "123", "expiry_month": 12, "expiry_year": 2030},
        headers=headers,
    )
    assert pan.status_code == 422
    assert "CVC" in pan.text
    assert client.get("/api/vault/cards", headers=headers).json() == []

    bad_last4 = client.post(
        "/api/vault/cards",
        json={"last4": "444", "expiry_month": 3, "expiry_year": 2031},
        headers=headers,
    )
    assert bad_last4.status_code == 422

    created = client.post(
        "/api/vault/cards",
        json={"last4": "4444", "brand": "mastercard", "expiry_month": 3, "expiry_year": 2031, "label": "업무용"},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    card = created.json()
    assert card["last4"] == "4444"
    assert card["brand"] == "mastercard"
    assert "5555" not in json.dumps(card)

    listed = client.get("/api/vault/cards", headers=headers)
    assert listed.status_code == 200 and len(listed.json()) == 1
    assert client.delete(f"/api/vault/cards/{card['id']}", headers=headers).status_code == 200
    assert client.get("/api/vault/cards", headers=headers).json() == []


def test_vault_records_are_private_to_their_owner(enabled_client):
    client = enabled_client
    owner = signup(client, "owner@example.com")
    other = signup(client, "other@example.com")
    login = client.post(
        "/api/vault/logins", json={"site": "example.com", "username": "me", "password": PASSWORD}, headers=owner,
    ).json()

    assert client.get("/api/vault/logins", headers=other).json() == []
    assert client.delete(f"/api/vault/logins/{login['id']}", headers=other).status_code == 404
    assert len(client.get("/api/vault/logins", headers=owner).json()) == 1


def test_vault_input_validation(enabled_client):
    client = enabled_client
    headers = signup(client)
    assert client.post(
        "/api/vault/logins", json={"site": "example.com", "username": "", "password": "pw"}, headers=headers,
    ).status_code == 422
    assert client.post(
        "/api/vault/logins", json={"site": "localhost", "username": "me", "password": "pw"}, headers=headers,
    ).status_code == 400
    assert client.post(
        "/api/vault/logins",
        json={"site": "example.com", "username": "me", "password": "pw", "totp_secret": "nope!"},
        headers=headers,
    ).status_code == 400
    assert client.post(
        "/api/vault/cards",
        json={"last4": "111", "expiry_month": 1, "expiry_year": 2030},
        headers=headers,
    ).status_code == 422
    assert client.post(
        "/api/vault/cards",
        json={"last4": "1111", "cvc": "123", "expiry_month": 1, "expiry_year": 2030},
        headers=headers,
    ).status_code == 422
