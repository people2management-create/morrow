from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet

from app import config
from app.database import get_db, init_db
from app.services import browser_session, vault
from app.services.browser_session import (
    BrowserError,
    BrowserSessionManager,
    HandoverRequired,
    MemoryBrowserDriver,
    SessionMissing,
    UrlBlocked,
    validate_url,
)

PUBLIC_RESOLVER = lambda host: ["93.184.216.34"]  # noqa: E731 - test double


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_pages() -> dict:
    return {
        "https://example.com/login": {
            "title": "로그인",
            "text": "아이디와 비밀번호를 입력하세요. " * 40,
            "elements": [
                {"role": "textbox", "name": "아이디", "tag": "input", "input_type": "text"},
                {"role": "textbox", "name": "비밀번호", "tag": "input", "input_type": "password"},
                {"role": "button", "name": "로그인", "tag": "button", "click_url": "https://example.com/home"},
                {"role": "link", "name": "비밀번호 찾기", "tag": "a", "href": "https://example.com/reset"},
            ],
        },
        "https://example.com/home": {"title": "홈", "text": "환영합니다", "elements": []},
        "https://shop.example.com/pay": {
            "title": "주문",
            "text": "결제 금액 12,000원",
            "elements": [{"role": "button", "name": "결제하기", "tag": "button"}],
        },
    }


@pytest.fixture
def manager(isolated_database):
    init_db()
    with get_db() as conn:
        for user_id, email in (("user-1", "one@example.test"), ("user-2", "two@example.test")):
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, email, "hash", "2026-01-01T00:00:00+00:00"),
            )
    pages = make_pages()
    clock = FakeClock()
    drivers: list[MemoryBrowserDriver] = []

    def factory() -> MemoryBrowserDriver:
        driver = MemoryBrowserDriver(pages)
        drivers.append(driver)
        return driver

    instance = BrowserSessionManager(driver_factory=factory, clock=clock, resolver=PUBLIC_RESOLVER)
    try:
        yield instance, drivers, clock, pages
    finally:
        instance.reset()


@pytest.fixture
def vault_login(isolated_database, monkeypatch):
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return vault.add_login("user-1", site="example.com", username="me@example.com", password="correct-horse")


# --- URL safety ---------------------------------------------------------------


def test_public_urls_are_normalized():
    assert validate_url("https://example.com/login?x=1#section", resolver=PUBLIC_RESOLVER) == "https://example.com/login?x=1"
    assert validate_url("http://EXAMPLE.com", resolver=PUBLIC_RESOLVER) == "http://example.com/"
    assert validate_url("https://example.com:8443/a", resolver=PUBLIC_RESOLVER) == "https://example.com:8443/a"
    assert validate_url("http://93.184.216.34/a", resolver=PUBLIC_RESOLVER) == "http://93.184.216.34/a"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<b>x</b>",
        "ftp://example.com/file",
        "http://user:password@example.com/",
        "http://localhost/",
        "http://LOCALHOST:8080/admin",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1/",
        "http://10.1.2.3/",
        "http://172.20.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "",
        "https://example.com/" + "a" * 4000,
    ],
)
def test_dangerous_urls_are_blocked(url):
    with pytest.raises(UrlBlocked):
        validate_url(url, resolver=PUBLIC_RESOLVER)


def test_host_name_that_resolves_to_a_private_address_is_blocked():
    with pytest.raises(UrlBlocked):
        validate_url("https://internal.example.com/", resolver=lambda host: ["10.0.0.5"])
    with pytest.raises(UrlBlocked):
        validate_url("https://mixed.example.com/", resolver=lambda host: ["93.184.216.34", "192.168.0.9"])


def test_unresolvable_host_is_blocked():
    with pytest.raises(UrlBlocked):
        validate_url("https://does-not-exist.example/", resolver=lambda host: [])


def test_private_networks_can_be_enabled_explicitly():
    assert validate_url("http://127.0.0.1:8080/", allow_private=True) == "http://127.0.0.1:8080/"
    assert validate_url("http://localhost/", allow_private=True) == "http://localhost/"


# --- lifecycle ----------------------------------------------------------------


def test_open_snapshot_click_and_close(manager):
    sessions, drivers, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    assert detail["status"] == "active"
    assert detail["url"] == "https://example.com/login"
    assert detail["title"] == "로그인"

    snapshot = sessions.snapshot("user-1", detail["session_id"], max_chars=500, max_elements=2)
    assert snapshot["text_truncated"] is True
    assert len(snapshot["text"]) == 500
    assert [element["ref"] for element in snapshot["elements"]] == ["e1", "e2"]
    assert snapshot["elements"][1]["input_type"] == "password"

    clicked = sessions.click("user-1", detail["session_id"], "e3")
    assert clicked["url"] == "https://example.com/home"
    assert drivers[0].clicks == ["e3"]

    closed = sessions.close("user-1", detail["session_id"])
    assert closed["status"] == "closed"
    assert drivers[0].closed is True
    with pytest.raises(SessionMissing):
        sessions.get("user-1", detail["session_id"])


def test_sessions_belong_to_the_user_who_opened_them(manager):
    sessions, _, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    for call in (
        lambda: sessions.get("user-2", detail["session_id"]),
        lambda: sessions.snapshot("user-2", detail["session_id"]),
        lambda: sessions.click("user-2", detail["session_id"], "e1"),
        lambda: sessions.close("user-2", detail["session_id"]),
    ):
        with pytest.raises(SessionMissing):
            call()
    assert sessions.list_sessions("user-2") == []
    assert sessions.list_sessions("user-1")[0]["session_id"] == detail["session_id"]


def test_idle_sessions_expire_and_are_marked_in_the_database(manager):
    sessions, drivers, clock, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    clock.advance(1801)
    with pytest.raises(SessionMissing):
        sessions.get("user-1", detail["session_id"])
    assert drivers[0].closed is True
    with get_db() as conn:
        row = conn.execute("SELECT status FROM browser_sessions WHERE id=?", (detail["session_id"],)).fetchone()
    assert row["status"] == "expired"


def test_session_limit_per_user(manager):
    sessions, _, _, _ = manager
    opened = [sessions.open("user-1", "https://example.com/login") for _ in range(3)]
    assert len(opened) == 3
    with pytest.raises(BrowserError):
        sessions.open("user-1", "https://example.com/login")
    # Another user is not affected by the first user's sessions.
    assert sessions.open("user-2", "https://example.com/login")["status"] == "active"


def test_a_closed_session_frees_its_slot(manager):
    sessions, _, _, _ = manager
    opened = [sessions.open("user-1", "https://example.com/login") for _ in range(3)]
    assert len(opened) == 3
    sessions.close("user-1", opened[0]["session_id"])
    reopened = sessions.open("user-1", "https://example.com/login")
    assert reopened["status"] == "active"
    assert len(sessions.list_sessions("user-1")) == 3
    with pytest.raises(BrowserError):
        sessions.open("user-1", "https://example.com/login")


def test_the_session_cap_comes_from_the_configured_limit(manager, monkeypatch):
    sessions, _, _, _ = manager
    monkeypatch.setenv("BROWSER_MAX_SESSIONS_PER_USER", "1")
    sessions.open("user-1", "https://example.com/login")
    with pytest.raises(BrowserError):
        sessions.open("user-1", "https://example.com/login")
    # The cap is per user, so another user opens its own single session.
    assert sessions.open("user-2", "https://example.com/login")["status"] == "active"


def test_expired_sessions_do_not_count_toward_the_cap(manager, monkeypatch):
    sessions, drivers, clock, _ = manager
    monkeypatch.setenv("BROWSER_MAX_SESSIONS_PER_USER", "2")
    sessions.open("user-1", "https://example.com/login")
    sessions.open("user-1", "https://example.com/login")
    with pytest.raises(BrowserError):
        sessions.open("user-1", "https://example.com/login")
    clock.advance(config.browser_session_ttl_seconds() + 1)
    # Re-opening expires the idle sessions first, so two fresh slots are available again.
    reopened = sessions.open("user-1", "https://example.com/login")
    assert reopened["status"] == "active"
    assert len(sessions.list_sessions("user-1")) == 1
    with get_db() as conn:
        statuses = [row["status"] for row in conn.execute("SELECT status FROM browser_sessions WHERE user_id='user-1'")]
    assert statuses.count("expired") == 2
    assert drivers[0].closed is True and drivers[1].closed is True


def test_a_redirect_into_a_private_address_is_refused(manager):
    sessions, drivers, _, pages = manager
    pages["https://example.com/go"] = {
        "title": "go",
        "text": "",
        "elements": [],
        "landing_url": "http://127.0.0.1/admin",
    }
    with pytest.raises(UrlBlocked):
        sessions.open("user-1", "https://example.com/go")
    assert drivers[0].closed is True
    assert sessions.list_sessions("user-1") == []


def test_click_that_lands_on_a_private_address_closes_the_session(manager):
    sessions, drivers, _, pages = manager
    pages["https://example.com/escape"] = {
        "title": "escape",
        "text": "",
        "elements": [{"name": "관리자", "tag": "a", "click_url": "http://127.0.0.1/admin"}],
    }
    session_id = sessions.open("user-1", "https://example.com/escape")["session_id"]
    with pytest.raises(UrlBlocked):
        sessions.click("user-1", session_id, "e1")
    assert drivers[-1].closed is True
    with pytest.raises(SessionMissing):
        sessions.get("user-1", session_id)


def test_unknown_or_malformed_refs_are_refused(manager):
    sessions, _, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    with pytest.raises(BrowserError):
        sessions.click("user-1", detail["session_id"], "e99")
    with pytest.raises(BrowserError):
        sessions.type_text("user-1", detail["session_id"], "e1", "")
    with pytest.raises(BrowserError):
        sessions.click("user-1", detail["session_id"], "not a ref!!")


def test_password_fields_reject_plain_typing(manager):
    sessions, drivers, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    with pytest.raises(BrowserError):
        sessions.type_text("user-1", detail["session_id"], "e2", "hunter2")
    assert drivers[0].typed == []


def test_typing_records_no_secret_in_the_result(manager):
    sessions, drivers, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    typed = sessions.type_text("user-1", detail["session_id"], "e1", "me@example.com")
    assert typed["typed_chars"] == len("me@example.com")
    assert "me@example.com" not in json.dumps(typed, ensure_ascii=False)
    assert drivers[0].typed == [("e1", "me@example.com")]


def test_payment_labels_are_flagged(manager):
    sessions, _, _, _ = manager
    detail = sessions.open("user-1", "https://shop.example.com/pay")
    result = sessions.click("user-1", detail["session_id"], "e1")
    assert result["risk_hint"] == "payment"
    assert result["element_name"] == "결제하기"


def test_handover_blocks_actions_until_resumed(manager):
    sessions, _, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    session_id = detail["session_id"]
    assert sessions.begin_handover("user-1", session_id, "결제 전 확인 필요")["status"] == "handover"
    with pytest.raises(HandoverRequired):
        sessions.click("user-1", session_id, "e1")
    # Reading the page is still allowed while waiting.
    assert sessions.snapshot("user-1", session_id)["elements"]
    with pytest.raises(HandoverRequired):
        sessions.resume("user-1", session_id)
    assert sessions.list_sessions("user-1")[0]["status"] == "handover"


def test_resume_accepts_an_approved_handover_approval(manager):
    sessions, _, _, _ = manager
    session_id = sessions.open("user-1", "https://example.com/login")["session_id"]
    sessions.begin_handover("user-1", session_id, "로그인 확인")
    with get_db() as conn:
        now = "2026-12-08T00:00:00+00:00"
        conn.execute(
            "INSERT INTO approvals(id,user_id,kind,payload_json,status,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                "approval-1", "user-1", "browser.handover",
                json.dumps({"session_id": session_id}), "approved", "key-1", now, now,
            ),
        )
    with pytest.raises(HandoverRequired):
        sessions.resume("user-1", session_id, "other-approval")
    resumed = sessions.resume("user-1", session_id, "approval-1")
    assert resumed["status"] == "active"
    assert resumed["elements"]


# --- secret fill --------------------------------------------------------------


def test_fill_secret_injects_the_value_without_returning_it(manager, vault_login):
    sessions, drivers, _, _ = manager
    detail = sessions.open("user-1", "https://example.com/login")
    result = sessions.fill_secret(
        "user-1", detail["session_id"], login_id=vault_login["id"], field="password", ref="e2",
    )
    assert result["filled"] is True
    assert result["username"] == "me@example.com"
    assert result["site"] == "example.com"
    assert "correct-horse" not in json.dumps(result, ensure_ascii=False)
    assert drivers[0].filled == [("e2", "correct-horse")]
    with get_db() as conn:
        details = "\n".join(row["details_json"] for row in conn.execute("SELECT details_json FROM audit_log").fetchall())
    assert "correct-horse" not in details
    assert vault_login["id"] in details


def test_fill_secret_refuses_http_pages(manager, vault_login):
    sessions, drivers, _, pages = manager
    pages["http://example.com/login"] = {"title": "insecure", "text": "", "elements": [{"name": "비밀번호"}]}
    session_id = sessions.open("user-1", "http://example.com/login")["session_id"]
    with pytest.raises(BrowserError):
        sessions.fill_secret("user-1", session_id, login_id=vault_login["id"], field="password", ref="e1")
    assert drivers[-1].filled == []


def test_fill_secret_refuses_a_site_mismatch(manager, vault_login):
    sessions, drivers, _, pages = manager
    pages["https://evil.example/login"] = {"title": "evil", "text": "", "elements": [{"name": "비밀번호"}]}
    session_id = sessions.open("user-1", "https://evil.example/login")["session_id"]
    with pytest.raises(BrowserError):
        sessions.fill_secret("user-1", session_id, login_id=vault_login["id"], field="password", ref="e1")
    assert drivers[-1].filled == []


def test_fill_secret_does_not_cross_users(manager, vault_login):
    sessions, _, _, _ = manager
    session_id = sessions.open("user-2", "https://example.com/login")["session_id"]
    with pytest.raises(BrowserError):
        sessions.fill_secret("user-2", session_id, login_id=vault_login["id"], field="password", ref="e2")


def test_fill_secret_is_blocked_during_handover(manager, vault_login):
    sessions, drivers, _, _ = manager
    session_id = sessions.open("user-1", "https://example.com/login")["session_id"]
    sessions.begin_handover("user-1", session_id, "확인 필요")
    with pytest.raises(HandoverRequired):
        sessions.fill_secret("user-1", session_id, login_id=vault_login["id"], field="password", ref="e2")
    assert drivers[0].filled == []


def test_driver_factory_uses_only_known_drivers(monkeypatch):
    from app import config

    monkeypatch.setenv("BROWSER_DRIVER", "memory")
    assert isinstance(browser_session.default_driver_factory(), MemoryBrowserDriver)
    monkeypatch.setenv("BROWSER_DRIVER", "something-else")
    assert config.browser_driver() == "playwright"
