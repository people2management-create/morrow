from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app import config, database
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


def test_card_stores_metadata_only_and_refuses_a_pan_or_cvc(vault_key, user_id):
    with pytest.raises(HTTPException) as expired:
        vault.add_card("user-1", last4="1111", expiry_month=1, expiry_year=2020)
    assert expired.value.status_code == 400
    with pytest.raises(HTTPException) as bad_last4:
        vault.add_card("user-1", last4="11", expiry_month=12, expiry_year=2030)
    assert bad_last4.value.status_code == 400
    with pytest.raises(HTTPException) as bad_brand:
        vault.add_card("user-1", last4="1111", brand="bitcoin", expiry_month=12, expiry_year=2030)
    assert bad_brand.value.status_code == 400

    card = vault.add_card(
        "user-1", last4="1111", brand="visa", expiry_month=12, expiry_year=2030,
        label="개인 카드", cardholder="KANG JUNHO",
    )
    assert set(card) == {
        "id", "label", "brand", "last4", "expiry_month", "expiry_year", "cardholder", "created_at", "updated_at",
    }
    assert card["last4"] == "1111"
    assert card["brand"] == "visa"
    assert CARD_NUMBER not in json.dumps(card, ensure_ascii=False)

    # The service has no parameter that could carry a PAN or a CVC anymore.
    with pytest.raises(TypeError):
        vault.add_card("user-1", number=CARD_NUMBER, cvc="123", expiry_month=12, expiry_year=2030)  # type: ignore[call-arg]

    # Neither column exists, so no ciphertext of a card can be written again.
    with get_db() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(vault_cards)").fetchall()}
    assert "card_encrypted" not in columns
    assert "cvc_encrypted" not in columns
    assert {"last4", "brand", "expiry_month", "expiry_year", "cardholder"} <= columns
    assert CARD_NUMBER not in _all_vault_text()

    assert vault.list_cards("user-1")[0]["last4"] == "1111"
    vault.delete_card("user-1", card["id"])
    assert vault.list_cards("user-1") == []


def test_migration_0024_keeps_card_metadata_and_drops_the_ciphertext(tmp_path):
    """An existing vault is upgraded in place: rows survive, secrets do not."""
    old_sql = (database.MIGRATIONS_DIR / "0023_vault_and_browser.sql").read_text(encoding="utf-8")
    new_sql = (database.MIGRATIONS_DIR / "0024_vault_cards_metadata_only.sql").read_text(encoding="utf-8")
    scratch = sqlite3.connect(tmp_path / "migration.sqlite3")
    scratch.row_factory = sqlite3.Row
    try:
        scratch.executescript(old_sql)
        scratch.execute(
            "INSERT INTO vault_cards(id,user_id,label,brand,last4,expiry_month,expiry_year,cardholder,"
            "card_encrypted,cvc_encrypted,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("card-1", "user-1", "개인 카드", "visa", "1111", 12, 2030, "KANG JUNHO",
             "old-pan-ciphertext", "old-cvc-ciphertext", "2026-01-01", "2026-01-01"),
        )
        scratch.commit()
        scratch.executescript(new_sql)
        scratch.commit()
        row = scratch.execute("SELECT * FROM vault_cards WHERE id='card-1'").fetchone()
        columns = {info[1] for info in scratch.execute("PRAGMA table_info(vault_cards)").fetchall()}
        leftovers = scratch.execute("SELECT name FROM sqlite_master WHERE name='vault_cards_metadata'").fetchone()
    finally:
        scratch.close()

    assert row is not None
    assert row["last4"] == "1111"
    assert row["label"] == "개인 카드"
    assert row["brand"] == "visa"
    assert row["expiry_month"] == 12 and row["expiry_year"] == 2030
    assert "card_encrypted" not in columns and "cvc_encrypted" not in columns
    assert columns == {
        "id", "user_id", "label", "brand", "last4", "expiry_month", "expiry_year",
        "cardholder", "created_at", "updated_at",
    }
    assert leftovers is None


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
    vault.add_card("user-1", last4="9999", brand="visa", expiry_month=6, expiry_year=2031)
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


def test_card_text_fields_refuse_a_pasted_card_number(vault_key):
    from pydantic import ValidationError

    from app.routers.vault import CardInput

    for field in ("label", "cardholder"):
        with pytest.raises(ValidationError):
            CardInput(last4="1111", expiry_month=12, expiry_year=2030, **{field: "Visa 4111 1111 1111 1111"})
    assert CardInput(last4="1111", expiry_month=12, expiry_year=2030, label="개인 카드 2027").label == "개인 카드 2027"
