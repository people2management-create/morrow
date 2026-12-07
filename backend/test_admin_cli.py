import json
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

import main as api
from app import cli, config


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "admin-cli.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    monkeypatch.setenv("SIGNUP_MODE", "open")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    with TestClient(api.app) as test_client:
        yield test_client


def test_reset_password_revokes_sessions_and_uses_interactive_input(client, monkeypatch, capsys):
    email = "owner@example.com"
    old_password = "old-password-123"
    new_password = "new-password-456"
    created = client.post("/api/auth/signup", json={"email": email, "password": old_password})
    assert created.status_code == 200
    old_token = created.json()["token"]
    client.cookies.clear()

    answers = iter([new_password, new_password])
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: next(answers))

    assert cli.main(["reset-password", email.upper()]) == 0
    assert "기존 세션은 모두 로그아웃" in capsys.readouterr().out
    assert client.get("/api/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": email, "password": old_password}).status_code == 401
    assert client.post("/api/auth/login", json={"email": email, "password": new_password}).status_code == 200

    with sqlite3.connect(config.DB_PATH) as conn:
        action, details = conn.execute(
            "SELECT action,details_json FROM audit_log WHERE action='auth.password_reset_cli'"
        ).fetchone()
    assert action == "auth.password_reset_cli"
    assert new_password not in details
    assert old_password not in details
    assert "pbkdf2_sha256" not in details


def test_reset_password_unknown_user_has_generic_error_and_exit_one(client, monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "long-enough-password")

    assert cli.main(["reset-password", "missing@example.com"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "해당 계정을 찾을 수 없습니다" in captured.err


def test_password_is_not_an_argv_option_or_positional_argument():
    parser = cli.build_parser()

    parsed = parser.parse_args(["reset-password", "person@example.com", "--password-stdin"])
    assert parsed.password_stdin is True
    with pytest.raises(SystemExit):
        parser.parse_args(["reset-password", "person@example.com", "not-an-argv-password"])
    with pytest.raises(SystemExit):
        parser.parse_args(["reset-password", "person@example.com", "--password", "not-an-argv-password"])


def test_reset_password_reads_matching_values_from_stdin(client, monkeypatch):
    email = "stdin-reset@example.com"
    created = client.post("/api/auth/signup", json={"email": email, "password": "old-password-123"})
    assert created.status_code == 200
    client.cookies.clear()
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("new-password-456\nnew-password-456\n"))

    assert cli.main(["reset-password", email, "--password-stdin"]) == 0
    assert client.post("/api/auth/login", json={"email": email, "password": "new-password-456"}).status_code == 200


def test_set_role_updates_user_and_writes_secret_free_audit(client):
    email = "role@example.com"
    created = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert created.status_code == 200

    assert cli.main(["set-role", email, "admin"]) == 0

    with sqlite3.connect(config.DB_PATH) as conn:
        role = conn.execute("SELECT role FROM users WHERE email=?", (email,)).fetchone()[0]
        action, details = conn.execute(
            "SELECT action,details_json FROM audit_log WHERE action='auth.role_changed_cli'"
        ).fetchone()
    assert role == "admin"
    assert action == "auth.role_changed_cli"
    assert json.loads(details) == {"role": "admin"}
    assert created.json()["token"] not in details


def test_list_users_prints_only_email_role_and_created_at(client, capsys):
    email = "list@example.com"
    password = "correct-horse-42"
    created = client.post("/api/auth/signup", json={"email": email, "password": password})
    assert created.status_code == 200

    assert cli.main(["list-users"]) == 0
    output = capsys.readouterr().out
    assert "이메일\t역할\t가입 시각" in output
    assert f"{email}\tuser\t" in output
    assert password not in output
    assert created.json()["token"] not in output
    assert "pbkdf2_sha256" not in output
    assert "token_hash" not in output
    assert all(len(line.split("\t")) == 3 for line in output.strip().splitlines())


def test_missing_database_is_not_created(tmp_path, monkeypatch, capsys):
    database = tmp_path / "missing.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database)

    assert cli.main(["list-users"]) == 1
    assert not database.exists()
    assert "데이터베이스 파일을 찾을 수 없습니다" in capsys.readouterr().err
