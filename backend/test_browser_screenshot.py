"""A password filled from the vault stays masked, including on the capture path.

``fill_secret`` puts a real password into the page. Everything that later reads the
page — the snapshot the model sees, and the screenshot the user gets — must not carry
that value:

* the snapshot never reads a field's value (``type=password`` fields have none to read),
* a screenshot masks every password/secret field, and
* if the page flips a secret field to plain text ("show password"), the capture is
  refused rather than taken.
"""

from __future__ import annotations

import copy
import json

import pytest

from app import config
from app.database import get_db
from app.services import browser_session, vault
from app.services.browser_playwright import _MARK_SECRET_JS, _REVEALED_SECRETS_JS
from app.services.browser_session import BrowserError, MemoryBrowserDriver, SESSIONS
from app.tools.builtin import build_registry
from test_browser_tools import client, ctx, current_user_id, open_session, signup  # noqa: F401

PASSWORD = "Captured-Pw-4Kx9"
PAGES = {
    "https://example.com/login": {
        "title": "로그인",
        "text": "아이디와 비밀번호를 입력하세요.",
        "elements": [
            {"role": "textbox", "name": "아이디", "tag": "input", "input_type": "text"},
            {"role": "textbox", "name": "비밀번호", "tag": "input", "input_type": "password"},
            {"role": "button", "name": "로그인", "tag": "button"},
        ],
    },
}


@pytest.fixture
def session(client, monkeypatch):  # noqa: F811 - reuses the shared browser test client
    # Own page set: the shared one is mutated by other tests in this process.
    monkeypatch.setattr(SESSIONS, "_driver_factory", lambda: MemoryBrowserDriver(copy.deepcopy(PAGES)))
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(user_id, site="example.com", username="me@example.com", password=PASSWORD)
    session_id = open_session(user_id)
    return client, headers, user_id, login, session_id


def _driver() -> MemoryBrowserDriver:
    return list(SESSIONS._sessions.values())[0].driver


def test_a_filled_password_is_masked_in_the_capture_and_never_in_the_snapshot(session):
    client, headers, user_id, login, session_id = session
    filled = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e2"},
    )
    assert filled.ok
    approved = client.post(f"/api/approvals/{filled.approval_id}/approve", headers=headers)
    assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
    driver = _driver()
    assert ("e2", PASSWORD) in driver.filled
    assert driver.secret_refs == {"e2"}

    # The field the page exposes to the model is still a password field, and its value
    # is nowhere in the snapshot text or element metadata.
    snapshot = build_registry().get("browser_snapshot").run(ctx(user_id), {"session_id": session_id})
    assert snapshot.ok
    assert PASSWORD not in json.dumps(snapshot.content, ensure_ascii=False)
    password_element = next(item for item in snapshot.content["elements"] if item["ref"] == "e2")
    assert password_element["input_type"] == "password"

    response = client.get(f"/api/browser/sessions/{session_id}/screenshot", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["X-Morrow-Password-Masked"] == "1"
    assert response.content == browser_session.MEMORY_PNG
    assert PASSWORD.encode() not in response.content
    assert driver.screenshots == 1

    with get_db() as conn:
        audits = [row[0] for row in conn.execute("SELECT action FROM audit_log").fetchall()]
    assert "browser.screenshot" in audits
    with get_db() as conn:
        details = " ".join(
            row[0] for row in conn.execute(
                "SELECT details_json FROM audit_log WHERE action='browser.screenshot'"
            ).fetchall()
        )
    assert PASSWORD not in details


def test_a_page_that_reveals_the_password_stops_the_capture(session):
    client, headers, user_id, login, session_id = session
    filled = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e2"},
    )
    assert filled.ok
    client.post(f"/api/approvals/{filled.approval_id}/approve", headers=headers)
    driver = _driver()
    assert driver.screenshot() == browser_session.MEMORY_PNG

    # A "show password" button switched the field to plain text.
    for element in driver.elements:
        if element["ref"] == "e2":
            element["input_type"] = "text"
    assert driver.revealed_secret_refs() == ["e2"]

    response = client.get(f"/api/browser/sessions/{session_id}/screenshot", headers=headers)
    assert response.status_code == 409
    assert "캡처하지 않았습니다" in response.text
    assert driver.screenshots == 1  # the refused capture took none

    with pytest.raises(BrowserError):
        SESSIONS.screenshot(user_id, session_id)


def test_a_capture_of_a_page_without_a_secret_field_is_allowed(session):
    _client, _headers, user_id, _login, session_id = session
    capture = SESSIONS.screenshot(user_id, session_id)
    assert capture["password_fields_masked"] is True
    assert capture["bytes"] == len(browser_session.MEMORY_PNG)


def test_the_driver_marks_only_password_fields_and_detects_a_revealed_one():
    # Only a password field is marked, so a TOTP code typed into a text field does not
    # turn every later capture into a refusal.
    assert "type === 'password'" in _MARK_SECRET_JS
    assert "morrowSecret" in _MARK_SECRET_JS
    # Detection compares the live type against password, never the value.
    assert "morrowSecret" in _REVEALED_SECRETS_JS
    assert "!== 'password'" in _REVEALED_SECRETS_JS
    assert "value" not in _REVEALED_SECRETS_JS
    assert "value" not in _MARK_SECRET_JS


def test_the_playwright_capture_masks_password_fields_before_taking_a_shot():
    import inspect

    from app.services import browser_playwright

    source = inspect.getsource(browser_playwright.PlaywrightDriver.screenshot)
    assert "revealed_secret_refs()" in source
    assert "mask=" in source
    assert "input[type=\"" in source


def test_migrations_and_defaults_stay_off_and_unconfigured(monkeypatch):
    monkeypatch.delenv("BROWSER_ENABLED", raising=False)
    monkeypatch.delenv("BROWSER_ALLOW_PRIVATE_NETWORKS", raising=False)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEYS", raising=False)
    assert config.browser_enabled() is False
    assert config.browser_allow_private_networks() is False
    assert config.vault_encryption_keys() == ()
