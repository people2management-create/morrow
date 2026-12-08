"""Planted secrets must never reach the database (outside ciphertext), logs, or results."""

from __future__ import annotations

import json
import logging

from app import config
from app.services import browser_playwright, vault
from app.services.browser_session import SESSIONS
from app.tools.builtin import build_registry
from test_browser_tools import client, ctx, current_user_id, open_session, signup  # noqa: F401

PLANTED_PASSWORD = "PlantedPw-7Qx2-zz9"
PLANTED_TOTP = "JBSWY3DPEHPK3PXP"
PLANTED_CARD = "4111111111111111"
PLANTED_CVC = "7391"


def _database_bytes() -> bytes:
    data = b""
    for suffix in ("", "-wal"):
        path = config.DB_PATH.with_name(config.DB_PATH.name + suffix)
        if path.exists():
            data += path.read_bytes()
    return data


def test_planted_secrets_never_leave_the_vault_in_clear(client, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(
        user_id, site="example.com", username="me@example.com", password=PLANTED_PASSWORD, totp_secret=PLANTED_TOTP,
    )
    card = client.post(
        "/api/vault/cards",
        json={"last4": PLANTED_CARD[-4:], "brand": "visa", "expiry_month": 12, "expiry_year": 2031},
        headers=headers,
    )
    assert card.status_code == 200, card.text
    # A PAN or CVC is not accepted at all, so it cannot be planted in the first place.
    refused = client.post(
        "/api/vault/cards",
        json={"number": PLANTED_CARD, "cvc": PLANTED_CVC, "expiry_month": 12, "expiry_year": 2031},
        headers=headers,
    )
    assert refused.status_code == 422
    session_id = open_session(user_id)
    driver = list(SESSIONS._sessions.values())[0].driver
    registry = build_registry()
    outputs = []
    for field, ref in (("password", "e2"), ("totp", "e1")):
        result = registry.get("browser_fill_secret").request_approval(
            ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": field, "ref": ref},
        )
        outputs.append(json.dumps([result.content, result.summary, result.approval_preview], ensure_ascii=False))
        if result.ok:
            approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
            outputs.append(approved.text)
    assert ("e2", PLANTED_PASSWORD) in driver.filled
    snapshot = registry.get("browser_snapshot").run(ctx(user_id), {"session_id": session_id})
    outputs.append(json.dumps([snapshot.content, snapshot.summary], ensure_ascii=False))
    for path in ("/api/vault/logins", "/api/vault/cards", "/api/vault/status", "/api/approvals"):
        outputs.append(client.get(path, headers=headers).text)

    blob = _database_bytes() + "\n".join(outputs).encode() + caplog.text.encode()
    for planted in (PLANTED_PASSWORD, PLANTED_TOTP, PLANTED_CARD, PLANTED_CVC):
        assert planted.encode() not in blob, planted
    assert b"1111" in _database_bytes()  # last4 metadata is expected


def test_snapshot_script_never_reads_a_field_value():
    script = browser_playwright._SNAPSHOT_JS
    assert "el.innerText || el.value" not in script
    assert "isButtonInput ? el.value" in script


def test_fill_secret_only_targets_a_password_input(client):  # noqa: F811
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(user_id, site="example.com", username="me@example.com", password=PLANTED_PASSWORD)
    session_id = open_session(user_id)
    driver = list(SESSIONS._sessions.values())[0].driver
    result = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e1"},
    )
    if result.ok:
        approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
        assert approved.json()["status"] == "failed"
    assert driver.filled == []
