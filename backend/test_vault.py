from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app import config
from app.database import get_db, init_db
from app.services import vault

PASSWORD = "hunter2-very-secret"
TOTP_SEED = base64.b32encode(b"12345678901234567890").decode()
CARD_NUMBER = "4111111111111111"


@pytest.fixture
def vault_key(monkeypatch, isolated_database):
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    init_db()
    return isolated_database


@pytest.fixture
def user_id(vault_key):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("user-1", "vault@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("user-2", "other@example.test", "hash", "2026-01-01T00:00:00+00:00"),
        )
    return "user-1"


def _login(**overrides):
    payload = {
        "site": "https://github.com/login",
        "username": "me@example.com",
        "password": PASSWORD,
        "totp_secret": TOTP_SEED,
        "label": "회사 계정",
    }
    payload.update(overrides)
    return vault.add_login("user-1", **payload)


def _all_vault_text(user_id: str = "user-1") -> str:
    with get_db() as conn:
        logins = [dict(row) for row in conn.execute("SELECT * FROM vault_logins WHERE user_id=?", (user_id,)).fetchall()]
        cards = [dict(row) for row in conn.execute("SELECT * FROM vault_cards WHERE user_id=?", (user_id,)).fetchall()]
    return json.dumps(logins + cards, ensure_ascii=False, default=str)


def test_login_is_encrypted_at_rest_and_returns_metadata_only(vault_key, user_id):
    stored = _login()

    assert set(stored) == {"id", "site", "username", "label", "has_totp", "created_at", "updated_at"}
    assert stored["site"] == "github.com"
    assert stored["username"] == "me@example.com"
    assert stored["has_totp"] is True
    assert PASSWORD not in json.dumps(stored, ensure_ascii=False)

    dump = _all_vault_text()
    assert PASSWORD not in dump
    assert TOTP_SEED not in dump
    with get_db() as conn:
        row = conn.execute("SELECT password_encrypted,totp_secret_encrypted FROM vault_logins").fetchone()
    assert PASSWORD not in row["password_encrypted"]
    assert TOTP_SEED not in row["totp_secret_encrypted"]
    # The ciphertext opens only with the configured key.
    assert json.loads(Fernet(config.vault_encryption_key().encode()).decrypt(row["password_encrypted"].encode()))["password"] == PASSWORD


def test_secret_fill_returns_a_masked_value_and_refuses_another_site(vault_key, user_id):
    stored = _login()

    secret = vault.secret_for_fill("user-1", stored["id"], "password", expected_site="github.com")
    assert secret.value == PASSWORD
    assert secret.username == "me@example.com"
    assert secret.site == "github.com"
    assert PASSWORD not in repr(secret)
    assert "***" not in repr(secret) or PASSWORD not in repr(secret)

    with pytest.raises(HTTPException) as mismatch:
        vault.secret_for_fill("user-1", stored["id"], "password", expected_site="evil.example")
    assert mismatch.value.status_code == 409
    with pytest.raises(HTTPException) as site_mismatch:
        vault.require_login_for_site("user-1", stored["id"], "evil.example")
    assert site_mismatch.value.status_code == 409


def test_totp_fill_uses_the_stored_seed_without_exposing_it(vault_key, user_id):
    stored = _login()
    secret = vault.secret_for_fill("user-1", stored["id"], "totp", expected_site="github.com")
    assert len(secret.value) == 6 and secret.value.isdigit()
    assert TOTP_SEED not in repr(secret)

    no_totp = _login(site="gitlab.com", username="me@example.com", totp_secret=None)
    with pytest.raises(HTTPException) as missing:
        vault.secret_for_fill("user-1", no_totp["id"], "totp", expected_site="gitlab.com")
    assert missing.value.status_code == 404


def test_duplicate_login_is_a_conflict_and_update_changes_only_the_secret(vault_key, user_id):
    stored = _login()
    with pytest.raises(HTTPException) as duplicate:
        _login(label="다른 라벨")
    assert duplicate.value.status_code == 409

    updated = vault.update_login("user-1", stored["id"], password="new-password-9", totp_secret="")
    assert updated["has_totp"] is False
    assert updated["created_at"] == stored["created_at"]
    secret = vault.secret_for_fill("user-1", stored["id"], "password", expected_site="github.com")
    assert secret.value == "new-password-9"


def test_a_ciphertext_swapped_between_rows_is_detected(vault_key, user_id):
    first = _login()
    second = vault.add_login("user-1", site="gitlab.com", username="me@example.com", password="other-password")
    with get_db() as conn:
        first_row = conn.execute("SELECT password_encrypted FROM vault_logins WHERE id=?", (first["id"],)).fetchone()
        conn.execute("UPDATE vault_logins SET password_encrypted=? WHERE id=?", (first_row["password_encrypted"], second["id"]))

    with pytest.raises(HTTPException) as swapped:
        vault.secret_for_fill("user-1", second["id"], "password", expected_site="gitlab.com")
    assert swapped.value.status_code == 409


def test_missing_key_fails_closed_but_metadata_stays_readable(vault_key, user_id, monkeypatch):
    stored = _login()
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY")

    with pytest.raises(HTTPException) as unconfigured:
        vault.secret_for_fill("user-1", stored["id"], "password", expected_site="github.com")
    assert unconfigured.value.status_code == 503
    with pytest.raises(HTTPException) as cannot_save:
        vault.add_login("user-1", site="example.com", username="x", password="y")
    assert cannot_save.value.status_code == 503

    assert vault.list_logins("user-1")[0]["id"] == stored["id"]
    assert vault.vault_status("user-1")["configured"] is False


def test_logins_are_scoped_to_one_user(vault_key, user_id):
    stored = _login()
    assert vault.list_logins("user-2") == []
    with pytest.raises(HTTPException) as missing:
        vault.secret_for_fill("user-2", stored["id"], "password", expected_site="github.com")
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as cannot_delete:
        vault.delete_login("user-2", stored["id"])
    assert cannot_delete.value.status_code == 404
    assert vault.list_logins("user-1")[0]["id"] == stored["id"]


def test_site_input_is_normalized_and_invalid_input_is_refused(vault_key, user_id):
    stored = vault.add_login("user-1", site="https://WWW.GitHub.com/login?next=1", username="u", password="p")
    assert stored["site"] == "github.com"
    for bad in ("", "localhost", "http://user:pw@github.com", "not a host", "ftp://github.com"):
        with pytest.raises(HTTPException):
            vault.add_login("user-1", site=bad, username="u2", password="p")


def test_totp_matches_rfc_6238_vectors():
    seed = base64.b32encode(b"12345678901234567890").decode()
    assert vault.totp_code(seed, at=datetime.fromtimestamp(59, tz=timezone.utc), digits=8) == "94287082"
    assert vault.totp_code(seed, at=datetime.fromtimestamp(1111111109, tz=timezone.utc), digits=8) == "07081804"
    assert vault.totp_code(seed, at=datetime.fromtimestamp(59, tz=timezone.utc)) == "287082"
    assert vault.totp_code(seed.lower(), at=datetime.fromtimestamp(59, tz=timezone.utc)) == "287082"
    with pytest.raises(ValueError):
        vault.totp_code("not-base32!!")


def test_card_is_validated_and_only_metadata_is_returned(vault_key, user_id):
    with pytest.raises(HTTPException) as bad_luhn:
        vault.add_card("user-1", number="4111111111111112", cvc="123", expiry_month=12, expiry_year=2030)
    assert bad_luhn.value.status_code == 400
    with pytest.raises(HTTPException) as expired:
        vault.add_card("user-1", number=CARD_NUMBER, cvc="123", expiry_month=1, expiry_year=2020)
    assert expired.value.status_code == 400
    with pytest.raises(HTTPException) as bad_cvc:
        vault.add_card("user-1", number=CARD_NUMBER, cvc="12a", expiry_month=12, expiry_year=2030)
    assert bad_cvc.value.status_code == 400

    card = vault.add_card(
        "user-1", number="4111 1111 1111 1111", cvc="123", expiry_month=12, expiry_year=2030,
        label="개인 카드", cardholder="KANG JUNHO",
    )
    assert set(card) == {
        "id", "label", "brand", "last4", "expiry_month", "expiry_year", "cardholder", "created_at", "updated_at",
    }
    assert card["last4"] == "1111"
    assert card["brand"] == "visa"
    assert CARD_NUMBER not in json.dumps(card, ensure_ascii=False)
    assert "123" not in json.dumps({key: value for key, value in card.items() if key != "created_at"})

    dump = _all_vault_text()
    assert CARD_NUMBER not in dump
    with get_db() as conn:
        row = conn.execute("SELECT card_encrypted,cvc_encrypted FROM vault_cards").fetchone()
    cipher = Fernet(config.vault_encryption_key().encode())
    assert json.loads(cipher.decrypt(row["card_encrypted"].encode()))["card_number"] == CARD_NUMBER
    assert json.loads(cipher.decrypt(row["cvc_encrypted"].encode()))["cvc"] == "123"

    assert vault.list_cards("user-1")[0]["last4"] == "1111"
    vault.delete_card("user-1", card["id"])
    assert vault.list_cards("user-1") == []


def test_delete_login_removes_the_row_and_secret(vault_key, user_id):
    stored = _login()
    vault.delete_login("user-1", stored["id"])
    assert vault.list_logins("user-1") == []
    with pytest.raises(HTTPException) as missing:
        vault.secret_for_fill("user-1", stored["id"], "password", expected_site="github.com")
    assert missing.value.status_code == 404
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM vault_logins").fetchone()[0] == 0


def test_invalid_totp_seed_is_rejected_before_storage(vault_key, user_id):
    with pytest.raises(HTTPException) as invalid:
        vault.add_login("user-1", site="example.com", username="u", password="p", totp_secret="1234")
    assert invalid.value.status_code == 400
    assert vault.list_logins("user-1") == []


def test_vault_status_counts_without_names(vault_key, user_id):
    _login()
    vault.add_card("user-1", number=CARD_NUMBER, cvc="999", expiry_month=6, expiry_year=2031)
    status = vault.vault_status("user-1")
    assert status == {"configured": True, "logins": 1, "cards": 1}
    assert "github" not in json.dumps(status)


def test_audit_rows_carry_ids_and_no_secrets(vault_key, user_id):
    stored = _login()
    with get_db() as conn:
        conn.execute("SELECT 1")  # keep the fixture's connection open
    secret = vault.secret_for_fill("user-1", stored["id"], "password", expected_site="github.com")
    assert secret.value == PASSWORD
    with get_db() as conn:
        details = [row["details_json"] for row in conn.execute("SELECT details_json FROM audit_log").fetchall()]
    joined = "\n".join(details)
    assert PASSWORD not in joined
    assert stored["id"] in joined


def test_sqlite_unique_index_also_guards_a_race(vault_key, user_id):
    stored = _login()
    with pytest.raises(sqlite3.IntegrityError):
        with get_db() as conn:
            conn.execute(
                "INSERT INTO vault_logins(id,user_id,site,username,label,password_encrypted,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("dup", "user-1", stored["site"], stored["username"], "", "x", "now", "now"),
            )
