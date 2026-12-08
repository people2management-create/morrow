"""Vault key rotation: several keys open old rows, the primary key writes new ones.

The rotation story these tests pin down:

1. ``VAULT_ENCRYPTION_KEYS`` lists the primary key first; ``VAULT_ENCRYPTION_KEY`` keeps
   working as the single-key form and as the last decryption fallback.
2. Ciphertext written under an older key still opens while that key is listed.
3. ``rotate_key_material()`` re-encrypts those rows under the primary key, keeps the
   site/username binding, and writes an audit row.
4. A row no listed key can open is counted and left untouched — a lost key never
   destroys the rest of the vault.
"""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.fernet import Fernet, InvalidToken

from app import config
from app.database import get_db, init_db
from app.services import vault

PASSWORD = "rotate-me-9Qx"
TOTP_SEED = base64.b32encode(b"12345678901234567890").decode()


@pytest.fixture
def database(isolated_database):
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("user-1", "rotate@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("user-2", "second@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )
    return isolated_database


def _use_keys(monkeypatch, *keys: str) -> None:
    monkeypatch.setenv("VAULT_ENCRYPTION_KEYS", ",".join(keys))
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY", raising=False)


def _token(login_id: str, column: str = "password_encrypted") -> str:
    with get_db() as conn:
        return str(conn.execute(f"SELECT {column} FROM vault_logins WHERE id=?", (login_id,)).fetchone()[0])


def _opens_with(key: str, token: str) -> bool:
    try:
        Fernet(key.encode()).decrypt(token.encode("ascii"))
        return True
    except (InvalidToken, ValueError, TypeError):
        return False


def test_configured_keys_keep_the_primary_first_and_accept_the_legacy_single_key(monkeypatch):
    primary = Fernet.generate_key().decode()
    older = Fernet.generate_key().decode()
    monkeypatch.setenv("VAULT_ENCRYPTION_KEYS", f" {primary} , {older} , {primary} ")
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", older)
    assert config.vault_encryption_keys() == (primary, older)
    assert config.vault_encryption_key() == primary

    monkeypatch.setenv("VAULT_ENCRYPTION_KEYS", "")
    assert config.vault_encryption_keys() == (older,)
    assert config.vault_encryption_key() == older

    monkeypatch.delenv("VAULT_ENCRYPTION_KEY")
    assert config.vault_encryption_keys() == ()
    assert config.vault_encryption_key() is None


def test_an_old_key_listed_second_still_opens_what_it_wrote(monkeypatch, database):
    old = Fernet.generate_key().decode()
    new = Fernet.generate_key().decode()
    _use_keys(monkeypatch, old)
    login = vault.add_login("user-1", site="example.com", username="me@example.com", password=PASSWORD, totp_secret=TOTP_SEED)
    old_token = _token(login["id"])
    assert _opens_with(old, old_token)

    # Rotation step 1: the new key becomes primary, the old one stays listed.
    _use_keys(monkeypatch, new, old)
    assert vault.secret_for_fill("user-1", login["id"], "password", expected_site="example.com").value == PASSWORD
    assert vault.secret_for_fill("user-1", login["id"], "totp", expected_site="example.com").value

    # A secret saved now is encrypted with the new primary key only.
    second = vault.add_login("user-1", site="example.net", username="me@example.com", password="second-secret")
    new_token = _token(second["id"])
    assert _opens_with(new, new_token)
    assert not _opens_with(old, new_token)
    # Reading an old row does not rewrite it — only an explicit rotation does.
    assert _token(login["id"]) == old_token


def test_rotation_rewrites_every_row_under_the_primary_key_and_audits_it(monkeypatch, database):
    old = Fernet.generate_key().decode()
    new = Fernet.generate_key().decode()
    _use_keys(monkeypatch, old)
    login = vault.add_login("user-1", site="example.com", username="me@example.com", password=PASSWORD, totp_secret=TOTP_SEED)
    old_password_token = _token(login["id"])
    old_totp_token = _token(login["id"], "totp_secret_encrypted")

    _use_keys(monkeypatch, new, old)
    summary = vault.rotate_key_material()
    assert summary == {"rows": 1, "rotated": 1, "already_current": 0, "failed": 0}

    new_password_token = _token(login["id"])
    assert new_password_token != old_password_token
    assert _opens_with(new, new_password_token)
    assert not _opens_with(old, new_password_token)
    assert _opens_with(new, _token(login["id"], "totp_secret_encrypted"))
    assert not _opens_with(old, _token(login["id"], "totp_secret_encrypted"))
    assert _token(login["id"], "totp_secret_encrypted") != old_totp_token

    # The envelope body is unchanged, so the row still opens with its own binding and
    # the stored secret still reads back.
    assert vault.secret_for_fill("user-1", login["id"], "password", expected_site="example.com").value == PASSWORD
    with get_db() as conn:
        payload = json.loads(Fernet(new.encode()).decrypt(new_password_token.encode()))
    assert payload["site"] == "example.com" and payload["username"] == "me@example.com"

    with get_db() as conn:
        actions = [row[0] for row in conn.execute("SELECT action FROM audit_log").fetchall()]
    assert "vault.keys_rotated" in actions

    # The old key can now be removed from the list: nothing depends on it anymore.
    _use_keys(monkeypatch, new)
    assert vault.secret_for_fill("user-1", login["id"], "password", expected_site="example.com").value == PASSWORD
    assert vault.rotate_key_material() == {"rows": 1, "rotated": 0, "already_current": 1, "failed": 0}


def test_rotation_counts_rows_it_cannot_open_and_leaves_them_untouched(monkeypatch, database):
    lost = Fernet.generate_key().decode()
    other = Fernet.generate_key().decode()
    _use_keys(monkeypatch, lost)
    login = vault.add_login("user-1", site="example.com", username="me@example.com", password=PASSWORD)
    stranded = _token(login["id"])

    _use_keys(monkeypatch, other)
    summary = vault.rotate_key_material()
    assert summary == {"rows": 1, "rotated": 0, "already_current": 0, "failed": 1}
    assert _token(login["id"]) == stranded


def test_rotation_can_be_dry_run_and_scoped_to_one_user(monkeypatch, database):
    old = Fernet.generate_key().decode()
    new = Fernet.generate_key().decode()
    _use_keys(monkeypatch, old)
    mine = vault.add_login("user-1", site="example.com", username="me", password=PASSWORD)
    theirs = vault.add_login("user-2", site="example.com", username="them", password="other")
    mine_token = _token(mine["id"])
    theirs_token = _token(theirs["id"])

    _use_keys(monkeypatch, new, old)
    assert vault.rotate_key_material(dry_run=True) == {"rows": 2, "rotated": 2, "already_current": 0, "failed": 0}
    assert _token(mine["id"]) == mine_token
    assert _token(theirs["id"]) == theirs_token

    assert vault.rotate_key_material(user_id="user-1") == {"rows": 1, "rotated": 1, "already_current": 0, "failed": 0}
    assert _token(mine["id"]) != mine_token
    assert _token(theirs["id"]) == theirs_token
    assert _opens_with(old, _token(theirs["id"]))


def test_rotation_without_a_key_fails_closed(monkeypatch, database):
    from fastapi import HTTPException

    monkeypatch.delenv("VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEYS", raising=False)
    with pytest.raises(HTTPException) as unconfigured:
        vault.rotate_key_material()
    assert unconfigured.value.status_code == 503


def test_the_rotation_script_rewrites_the_database_it_is_pointed_at(monkeypatch, database):
    """The operator-facing script: DATABASE_PATH decides the vault it rotates."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    old = Fernet.generate_key().decode()
    new = Fernet.generate_key().decode()
    _use_keys(monkeypatch, old)
    login = vault.add_login("user-1", site="example.com", username="me@example.com", password=PASSWORD)
    old_token = _token(login["id"])

    backend_dir = Path(__file__).resolve().parent
    script = backend_dir / "scripts" / "rotate_vault_keys.py"
    environment = dict(os.environ)
    environment.pop("VAULT_ENCRYPTION_KEY", None)
    environment.update({
        "PYTHONPATH": str(backend_dir),
        "DATABASE_PATH": str(database),
        "VAULT_ENCRYPTION_KEYS": f"{new},{old}",
    })
    result = subprocess.run(
        [sys.executable, str(script), "--check"],
        capture_output=True, text=True, env=environment, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "확인" in result.stdout
    assert _token(login["id"]) == old_token

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, env=environment, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "재암호화 1건" in result.stdout
    assert _opens_with(new, _token(login["id"]))
    _use_keys(monkeypatch, new)
    assert vault.secret_for_fill("user-1", login["id"], "password", expected_site="example.com").value == PASSWORD
