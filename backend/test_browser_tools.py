from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import main as api
from app import config
from app.services import browser_session, vault
from app.services.browser_session import MemoryBrowserDriver, SESSIONS
from app.tools.base import ToolContext
from app.tools.browser_tools import BROWSER_TOOL_NAMES, browser_safe_args, build_browser_tools
from app.tools.builtin import build_registry, sanitize_tool_args, summarize_tool_args

PASSWORD = "correct-horse-battery"
PAGES = {
    "https://example.com/login": {
        "title": "로그인",
        "text": "아이디와 비밀번호를 입력하세요.",
        "elements": [
            {"role": "textbox", "name": "아이디", "tag": "input", "input_type": "text"},
            {"role": "textbox", "name": "비밀번호", "tag": "input", "input_type": "password"},
            {"role": "button", "name": "로그인", "tag": "button", "click_url": "https://example.com/home"},
        ],
    },
    "https://example.com/login?token=secret-token": {
        "title": "로그인",
        "text": "",
        "elements": [
            {"role": "textbox", "name": "아이디", "tag": "input", "input_type": "text"},
            {"role": "textbox", "name": "비밀번호", "tag": "input", "input_type": "password"},
            {"role": "button", "name": "로그인", "tag": "button"},
        ],
    },
    "https://example.com/home": {"title": "홈", "text": "환영합니다", "elements": []},
    "https://evil.example/login": {
        "title": "다른 사이트",
        "text": "",
        "elements": [{"role": "textbox", "name": "비밀번호", "tag": "input", "input_type": "password"}],
    },
}


def make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "browser.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def enable_browser(monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_ENABLED", "1")
    monkeypatch.setenv("BROWSER_DRIVER", "memory")
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    # The session manager was created at import time; give it the scripted pages.
    monkeypatch.setattr(SESSIONS, "_driver_factory", lambda: MemoryBrowserDriver(PAGES))
    # No DNS in tests: every host resolves to one public address.
    monkeypatch.setattr(browser_session, "_resolve_host_ips", lambda host: ["93.184.216.34"])


@pytest.fixture
def client(tmp_path, monkeypatch):
    enable_browser(monkeypatch)
    SESSIONS.reset()
    instance = make_client(tmp_path, monkeypatch)
    yield instance
    SESSIONS.reset()


def signup(client: TestClient, email: str = "browser@example.com") -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def current_user_id(client: TestClient, headers: dict[str, str]) -> str:
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = api.hashlib.sha256(token.encode()).hexdigest()
    with api.get_db() as conn:
        return str(conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0])


def ctx(user_id: str) -> ToolContext:
    return ToolContext(user_id=user_id, tool_call_id="call-1")


def open_session(user_id: str, url: str = "https://example.com/login") -> str:
    result = build_registry().get("browser_open").run(ctx(user_id), {"url": url})
    assert result.ok, result.content
    return result.content["session_id"]


def test_browser_tools_are_opt_in_and_append_after_the_existing_tools(monkeypatch):
    monkeypatch.delenv("BROWSER_ENABLED", raising=False)
    assert "browser_open" not in build_registry()
    assert "vault_list_logins" not in build_registry()

    monkeypatch.setenv("BROWSER_ENABLED", "1")
    registry = build_registry()
    names = registry.names()
    expected_order = [tool.name for tool in build_browser_tools()]
    assert names[-len(expected_order):] == expected_order
    assert set(expected_order) == BROWSER_TOOL_NAMES
    expected_risk = {
        "browser_open": "read",
        "browser_snapshot": "read",
        "browser_click": "write",
        "browser_type": "write",
        "browser_fill_secret": "write",
        "browser_request_handover": "write",
        "browser_resume": "read",
        "browser_close": "write",
        "vault_list_logins": "read",
        "vault_list_cards": "read",
    }
    for name, risk in expected_risk.items():
        tool = registry.get(name)
        assert tool.risk == risk
        if risk != "read":
            assert tool.request_approval is not None
    assert len(build_browser_tools()) == len(BROWSER_TOOL_NAMES)


def test_open_and_snapshot_return_untrusted_page_content(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    registry = build_registry()

    opened = registry.get("browser_open").run(ctx(user_id), {"url": "https://example.com/login"})
    assert opened.ok and opened.untrusted is True
    assert opened.content["url"] == "https://example.com/login"

    snapshot = registry.get("browser_snapshot").run(ctx(user_id), {"session_id": opened.content["session_id"], "max_elements": 3})
    assert snapshot.ok and snapshot.untrusted is True
    assert snapshot.content["text"].startswith("아이디와")
    assert [element["ref"] for element in snapshot.content["elements"]] == ["e1", "e2", "e3"]
    assert "요소 3개" in snapshot.summary


def test_click_waits_for_approval_and_executes_exactly_once(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    drivers = list(SESSIONS._sessions.values())[0].driver

    result = build_registry().get("browser_click").request_approval(ctx(user_id), {"session_id": session_id, "ref": "e3"})
    assert result.ok and result.approval_kind == "browser.click"
    assert drivers.clicks == []

    listed = client.get("/api/approvals", headers=headers).json()
    approval = next(item for item in listed if item["id"] == result.approval_id)
    assert approval["status"] == "pending"
    assert approval["payload"]["ref"] == "e3"
    assert approval["payload"]["element_name"] == "로그인"

    approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "approved"
    assert body["result"]["url"] == "https://example.com/home"
    assert drivers.clicks == ["e3"]

    replay = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert drivers.clicks == ["e3"]


def test_approval_cards_show_urls_without_query_tokens(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id, "https://example.com/login?token=secret-token")
    result = build_registry().get("browser_click").request_approval(ctx(user_id), {"session_id": session_id, "ref": "e3"})

    listed = client.get("/api/approvals", headers=headers).json()
    approval = next(item for item in listed if item["id"] == result.approval_id)
    assert "secret-token" not in json.dumps(approval, ensure_ascii=False)
    assert approval["payload"]["url"] == "https://example.com/login"
    assert "secret-token" not in json.dumps(result.approval_preview, ensure_ascii=False)


def test_click_approval_is_user_scoped(client):
    headers = signup(client, "owner@example.com")
    owner_id = current_user_id(client, headers)
    other_headers = signup(client, "intruder@example.com")
    session_id = open_session(owner_id)
    result = build_registry().get("browser_click").request_approval(ctx(owner_id), {"session_id": session_id, "ref": "e3"})

    denied = client.post(f"/api/approvals/{result.approval_id}/approve", headers=other_headers)
    assert denied.status_code == 404
    drivers = list(SESSIONS._sessions.values())[0].driver
    assert drivers.clicks == []


def test_approval_fails_when_the_page_changed_after_the_card(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    session = SESSIONS._sessions[session_id]
    result = build_registry().get("browser_click").request_approval(ctx(user_id), {"session_id": session_id, "ref": "e3"})
    assert result.ok

    session.driver.elements[2]["name"] = "회원 탈퇴"
    SESSIONS.snapshot(user_id, session_id)

    approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "failed"
    assert "바뀌었습니다" in approved.json()["result"]["message"]
    assert session.driver.clicks == []


def test_rejected_click_never_reaches_the_page(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    drivers = list(SESSIONS._sessions.values())[0].driver
    result = build_registry().get("browser_click").request_approval(ctx(user_id), {"session_id": session_id, "ref": "e3"})

    rejected = client.post(f"/api/approvals/{result.approval_id}/reject", headers=headers)
    assert rejected.status_code == 200
    assert drivers.clicks == []


def test_type_waits_for_approval_and_stays_out_of_observability(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    drivers = list(SESSIONS._sessions.values())[0].driver
    args = {"session_id": session_id, "ref": "e1", "text": "me@example.com"}

    assert sanitize_tool_args("browser_type", args) == {
        "session_id": session_id, "ref": "e1", "text": "redacted", "text_chars": len("me@example.com"),
    }
    assert "me@example.com" not in summarize_tool_args("browser_type", args)

    result = build_registry().get("browser_type").request_approval(ctx(user_id), args)
    assert result.approval_id and drivers.typed == []
    approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert drivers.typed == [("e1", "me@example.com")]
    assert "me@example.com" not in json.dumps(approved.json(), ensure_ascii=False)


def test_password_fields_refuse_plain_typing(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    result = build_registry().get("browser_type").request_approval(
        ctx(user_id), {"session_id": session_id, "ref": "e2", "text": PASSWORD},
    )
    assert result.ok is False
    assert "browser_fill_secret" in result.summary


def test_fill_secret_keeps_the_password_out_of_approvals_results_and_audit(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(user_id, site="example.com", username="me@example.com", password=PASSWORD)
    session_id = open_session(user_id)
    drivers = list(SESSIONS._sessions.values())[0].driver

    result = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e2"},
    )
    assert result.ok and result.approval_kind == "browser.fill_secret"
    assert PASSWORD not in json.dumps(result.content, ensure_ascii=False)
    assert PASSWORD not in json.dumps(result.approval_preview, ensure_ascii=False)
    assert drivers.filled == []

    listed = client.get("/api/approvals", headers=headers).json()
    approval = next(item for item in listed if item["id"] == result.approval_id)
    assert PASSWORD not in json.dumps(approval, ensure_ascii=False)
    assert approval["payload"]["site"] == "example.com"
    assert approval["payload"]["username"] == "me@example.com"

    approved = client.post(f"/api/approvals/{result.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert drivers.filled == [("e2", PASSWORD)]
    assert PASSWORD not in json.dumps(approved.json(), ensure_ascii=False)

    with api.get_db() as conn:
        audit_text = "\n".join(row["details_json"] for row in conn.execute("SELECT details_json FROM audit_log").fetchall())
        calls_text = "\n".join(row["args_json"] for row in conn.execute("SELECT args_json FROM tool_calls").fetchall())
    assert PASSWORD not in audit_text
    assert PASSWORD not in calls_text
    assert login["id"] in audit_text


def test_fill_secret_refuses_a_different_site_before_any_approval(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(user_id, site="example.com", username="me@example.com", password=PASSWORD)
    session_id = open_session(user_id, "https://evil.example/login")

    result = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e1"},
    )
    assert result.ok is False
    assert "사이트" in result.summary
    assert [item for item in client.get("/api/approvals", headers=headers).json() if item["kind"] == "browser.fill_secret"] == []


def test_fill_secret_requires_https(client, monkeypatch):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    login = vault.add_login(user_id, site="example.com", username="me@example.com", password=PASSWORD)
    in_secure = {**PAGES, "http://example.com/login": {"title": "insecure", "text": "", "elements": [{"name": "비밀번호"}]}}
    client  # keep the fixture's app/database alive
    monkeypatch.setattr(SESSIONS, "_driver_factory", lambda: MemoryBrowserDriver(in_secure))
    session_id = open_session(user_id, "http://example.com/login")

    result = build_registry().get("browser_fill_secret").request_approval(
        ctx(user_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e1"},
    )
    assert result.ok is False
    assert "HTTPS" in result.summary


def test_fill_secret_for_another_users_login_is_refused(client):
    headers = signup(client, "owner@example.com")
    owner_id = current_user_id(client, headers)
    other_headers = signup(client, "other@example.com")
    other_id = current_user_id(client, other_headers)
    login = vault.add_login(owner_id, site="example.com", username="me@example.com", password=PASSWORD)
    session_id = open_session(other_id)

    result = build_registry().get("browser_fill_secret").request_approval(
        ctx(other_id), {"session_id": session_id, "login_id": login["id"], "field": "password", "ref": "e2"},
    )
    assert result.ok is False
    assert "찾을 수 없" in result.summary


def test_handover_pauses_the_session_until_the_user_approves(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    registry = build_registry()

    paused = registry.get("browser_request_handover").request_approval(
        ctx(user_id), {"session_id": session_id, "reason": "결제 확정 전 확인이 필요합니다"},
    )
    assert paused.ok and paused.approval_kind == "browser.handover"
    assert SESSIONS.get(user_id, session_id)["status"] == "handover"

    blocked = registry.get("browser_click").request_approval(ctx(user_id), {"session_id": session_id, "ref": "e3"})
    assert blocked.ok is False
    assert "핸드오프" in blocked.summary

    early = registry.get("browser_resume").run(ctx(user_id), {"session_id": session_id})
    assert early.ok is False

    approved = client.post(f"/api/approvals/{paused.approval_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert SESSIONS.get(user_id, session_id)["status"] == "active"

    resumed = registry.get("browser_resume").run(ctx(user_id), {"session_id": session_id})
    assert resumed.ok and resumed.untrusted is True
    assert resumed.content["elements"]


def test_close_needs_no_approval_card(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    session_id = open_session(user_id)
    result = build_registry().get("browser_close").request_approval(ctx(user_id), {"session_id": session_id})
    assert result.ok is True
    assert result.approval_id is None
    assert result.content["status"] == "closed"
    with pytest.raises(browser_session.SessionMissing):
        SESSIONS.get(user_id, session_id)


def test_vault_listing_tools_return_metadata_only(client):
    headers = signup(client)
    user_id = current_user_id(client, headers)
    vault.add_login(user_id, site="example.com", username="me@example.com", password=PASSWORD)
    vault.add_card(user_id, number="4111111111111111", cvc="123", expiry_month=12, expiry_year=2030)

    registry = build_registry()
    logins = registry.get("vault_list_logins").run(ctx(user_id), {})
    cards = registry.get("vault_list_cards").run(ctx(user_id), {})
    assert logins.ok and cards.ok
    assert PASSWORD not in json.dumps(logins.content, ensure_ascii=False)
    assert "4111111111111111" not in json.dumps(cards.content, ensure_ascii=False)
    assert cards.content[0]["last4"] == "1111"
    assert "비밀번호는 노출되지 않습니다" in logins.summary


def test_browser_results_carry_a_browser_source_label():
    from app.services.untrusted import source_for_tool, source_kind_for_tool

    assert source_kind_for_tool("browser_snapshot") == "browser"
    assert source_for_tool("browser_snapshot", {"url": "https://example.com/login"}) == "browser:example.com"
    assert source_for_tool("browser_open", {"url": "https://example.com/"}) == "browser:example.com"


def test_sanitizers_never_record_secrets_or_query_strings():
    assert browser_safe_args("browser_open", {"url": "https://example.com/reset?token=abc123"}) == {
        "url": "https://example.com/reset",
    }
    assert browser_safe_args("browser_fill_secret", {
        "session_id": "a" * 32, "login_id": "login-1", "field": "password", "ref": "e2",
    }) == {"session_id": "a" * 32, "login_id": "login-1", "field": "password"}
    assert summarize_tool_args("browser_open", {"url": "https://example.com/reset?token=abc123"}) == "주소: https://example.com/reset"
