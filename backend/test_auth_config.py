import pytest
from fastapi.testclient import TestClient

import main as api
from app import config


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "auth-config.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    with TestClient(api.app) as test_client:
        yield test_client


@pytest.mark.parametrize("mode", ["open", "invite", "closed"])
def test_auth_config_is_public_and_contains_only_signup_mode(client, monkeypatch, mode):
    monkeypatch.setenv("SIGNUP_MODE", mode)

    response = client.get("/api/auth/config")

    assert response.status_code == 200
    assert response.json() == {"signup_mode": mode}
    assert response.headers["cache-control"] == "no-store"
