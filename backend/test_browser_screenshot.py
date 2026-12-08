"""Capture safeguards for vault-filled fields and the intentionally absent API route."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest

from app import config
from app.database import get_db
from app.routers.browser import router as browser_router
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


def test_screenshot_get_route_is_not_registered():
    route_path = "/api/browser/sessions/{session_id}/screenshot"
    assert not any(
        route.path == route_path and "GET" in (route.methods or set())
        for route in browser_router.routes
    )


def test_a_filled_password_is_masked_in_capture_and_never_in_snapshot(session):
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

    # The snapshot sent to the model never contains the field value.
    snapshot = build_registry().get("browser_snapshot").run(ctx(user_id), {"session_id": session_id})
    assert snapshot.ok
    assert PASSWORD not in json.dumps(snapshot.content, ensure_ascii=False)
    password_element = next(item for item in snapshot.content["elements"] if item["ref"] == "e2")
    assert password_element["input_type"] == "password"

    # The internal driver capture remains guarded, but there is no HTTP screenshot route.
    capture = SESSIONS.screenshot(user_id, session_id)
    assert capture["mime"] == "image/png"
    assert capture["image"] == browser_session.MEMORY_PNG
    assert PASSWORD.encode() not in capture["image"]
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

    # A "show password" action switched the originally-password field to plain text.
    for element in driver.elements:
        if element["ref"] == "e2":
            element["input_type"] = "text"
    assert driver.revealed_secret_refs() == ["e2"]

    with pytest.raises(BrowserError, match="캡처하지 않았습니다"):
        SESSIONS.screenshot(user_id, session_id)
    assert driver.screenshots == 1  # the refused capture took none


def test_a_capture_of_a_page_without_a_secret_field_is_allowed(session):
    _client, _headers, user_id, _login, session_id = session
    capture = SESSIONS.screenshot(user_id, session_id)
    assert capture["password_fields_masked"] is True
    assert capture["bytes"] == len(browser_session.MEMORY_PNG)


def test_vault_fills_mark_every_field_but_only_revealed_passwords_are_refused():
    driver = MemoryBrowserDriver({
        "https://example.com/form": {
            "elements": [
                {"tag": "input", "input_type": "text"},
                {"tag": "input", "input_type": "password"},
            ],
        },
    })
    driver.open("https://example.com/form")
    driver.fill_secret("e1", "one-time-code")
    driver.fill_secret("e2", PASSWORD)
    assert driver.secret_refs == {"e1", "e2"}
    assert driver.revealed_secret_refs() == []

    driver.elements[1]["input_type"] = "text"
    assert driver.revealed_secret_refs() == ["e2"]


def test_the_driver_marks_all_vault_fields_and_detects_revealed_passwords():
    # All fields get a data-morrow-secret marker; only an original password field gets
    # the additional marker used to refuse a "show password" capture.
    assert "el.dataset.morrowSecret = '1'" in _MARK_SECRET_JS
    assert "type === 'password'" in _MARK_SECRET_JS
    assert "morrowSecretPassword" in _MARK_SECRET_JS
    assert "[data-morrow-secret-password=\"1\"]" in _REVEALED_SECRETS_JS
    assert "!== 'password'" in _REVEALED_SECRETS_JS
    assert "value" not in _REVEALED_SECRETS_JS
    assert "value" not in _MARK_SECRET_JS


def test_capture_helper_includes_password_card_and_every_vault_marked_field():
    from app.services.browser_playwright import _CAPTURE_MASK_SELECTOR, mask_sensitive_fields_for_capture

    class FakePage:
        def locator(self, selector):
            return selector

    with mask_sensitive_fields_for_capture(FakePage()) as mask:
        assert mask == _CAPTURE_MASK_SELECTOR
    assert 'input[type="password"]' in mask
    assert '[autocomplete*="cc-"]' in mask
    assert '[data-morrow-secret="1"]' in mask


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


def _inside_capture_mask_context(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.With, ast.AsyncWith)):
            if any(_call_name(item.context_expr) == "mask_sensitive_fields_for_capture" for item in current.items):
                return True
    return False


def _enclosing_function_name(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str | None:
    current = node
    while current in parents:
        current = parents[current]
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
    return None


def test_every_playwright_screenshot_call_is_inside_the_masking_helper():
    paths = sorted((Path(__file__).parent / "app").rglob("*.py"))
    assert paths, "app sources must be found"
    capture_calls, delegated_calls, violations = _screenshot_audit(paths)
    assert not violations, "\n".join(violations)
    assert delegated_calls == 1
    assert capture_calls == 1


_CAPTURE_METHODS = {"screenshot", "pdf"}


def _screenshot_audit(paths: list[Path]) -> tuple[int, int, list[str]]:
    """Flag every way to reach a Playwright screenshot/PDF outside the masking helper.

    Besides direct ``x.screenshot(...)`` calls this also catches a bound method stored
    for later (``shoot = page.screenshot``) and ``getattr(page, "screenshot")``, and it
    requires the capture to pass ``mask=[...]`` built from the helper's yielded locator.
    """
    capture_calls = 0
    delegated_calls = 0
    violations: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        parents = {
            child: parent
            for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            where = f"{path}:{getattr(node, 'lineno', '?')}"
            if isinstance(node, ast.Attribute) and node.attr in _CAPTURE_METHODS:
                parent = parents.get(node)
                if not (isinstance(parent, ast.Call) and parent.func is node):
                    violations.append(f"capture method referenced but not called directly: {where}")
                    continue
                call = parent
                receiver = node.value
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in _CAPTURE_METHODS
            ):
                violations.append(f"getattr capture: {where}")
                continue
            else:
                continue
            # The session manager only delegates to the driver; the actual Playwright
            # capture must be in a lexical mask-helper context below.
            if isinstance(receiver, ast.Attribute) and receiver.attr == "driver" and node.attr == "screenshot":
                assert path.name == "browser_session.py"
                assert _enclosing_function_name(node, parents) == "screenshot"
                delegated_calls += 1
                continue
            if not _inside_capture_mask_context(call, parents):
                violations.append(f"unmasked capture call: {where}")
                continue
            mask_kw = next((kw.value for kw in call.keywords if kw.arg == "mask"), None)
            if not (isinstance(mask_kw, ast.List) and any(isinstance(el, ast.Name) and el.id == "mask" for el in mask_kw.elts)):
                violations.append(f"capture without mask=[mask]: {where}")
                continue
            capture_calls += 1
    return capture_calls, delegated_calls, violations


def test_screenshot_audit_catches_bypasses(tmp_path):
    cases = {
        "direct": "def f(page):\n    return page.screenshot()\n",
        "inside_no_mask": "def f(page):\n    with mask_sensitive_fields_for_capture(page) as mask:\n        return page.screenshot()\n",
        "inside_other_mask": "def f(page):\n    with mask_sensitive_fields_for_capture(page) as mask:\n        return page.screenshot(mask=[])\n",
        "alias": "def f(page):\n    with mask_sensitive_fields_for_capture(page) as mask:\n        shoot = page.screenshot\n        return shoot(mask=[mask])\n",
        "getattr": "def f(page):\n    with mask_sensitive_fields_for_capture(page) as mask:\n        return getattr(page, 'screenshot')(mask=[mask])\n",
        "pdf": "def f(page):\n    return page.pdf()\n",
        "locator": "def f(loc):\n    return loc.screenshot()\n",
    }
    for name, source in cases.items():
        path = tmp_path / f"{name}.py"
        path.write_text(source, encoding="utf-8")
        _, _, violations = _screenshot_audit([path])
        assert violations, name
    ok = tmp_path / "ok.py"
    ok.write_text(
        "def f(page):\n    with mask_sensitive_fields_for_capture(page) as mask:\n        return page.screenshot(type='png', mask=[mask])\n",
        encoding="utf-8",
    )
    capture_calls, _, violations = _screenshot_audit([ok])
    assert capture_calls == 1 and not violations


def test_playwright_capture_uses_the_masking_context():
    import inspect

    from app.services import browser_playwright

    source = inspect.getsource(browser_playwright.PlaywrightDriver.screenshot)
    assert "revealed_secret_refs()" in source
    assert "with mask_sensitive_fields_for_capture(page)" in source
    assert "page.screenshot(" in source
    assert "mask=[mask]" in source


def test_migrations_and_defaults_stay_off_and_unconfigured(monkeypatch):
    monkeypatch.delenv("BROWSER_ENABLED", raising=False)
    monkeypatch.delenv("BROWSER_ALLOW_PRIVATE_NETWORKS", raising=False)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEYS", raising=False)
    assert config.browser_enabled() is False
    assert config.browser_allow_private_networks() is False
    assert config.vault_encryption_keys() == ()
