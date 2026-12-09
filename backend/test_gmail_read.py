"""D8-gmail-read acceptance tests.

Only a fake Gmail API is used (``httpx.MockTransport``); no request leaves the
process. The tests cover the flag boundary (OAuth scope and tool registration),
untrusted wrapping, body/result caps, reconnect guidance, structured 401/403/429
errors, content-free audit records, and a static check that no write path exists.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import main as api
from app import config
from app.database import get_db
from app.services import gmail
from app.services.google_oauth import encrypt_google_tokens
from app.services.untrusted import source_for_tool, wrap_value
from app.tools.base import ToolContext
from app.tools.builtin import build_registry

BACKEND = Path(__file__).resolve().parent
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
RECONNECT = "Gmail 읽기 권한이 없습니다. 설정 › 연동에서 다시 연결하세요."


def _make_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "gmail.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    api.init_db()
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    config.GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    return TestClient(api.app)


def _signup(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/api/auth/signup", json={"email": email, "password": "correct-horse-42"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _user_id(headers: dict[str, str]) -> str:
    token = headers["Authorization"].split(" ", 1)[1]
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with get_db() as conn:
        row = conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()
    assert row is not None
    return str(row["user_id"])


def _google_env(monkeypatch) -> None:
    from cryptography.fernet import Fernet

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id-for-test")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret-for-test")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://example.test/api/integrations/google-calendar/callback")
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _store_token(user_id: str, scopes: list[str]) -> None:
    """Store an encrypted token grant (future expiry, so no refresh request happens)."""
    tokens = {"access_token": "fake-access-token", "refresh_token": "fake-refresh-token"}
    if scopes:
        tokens["scope"] = " ".join(scopes)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO google_tokens(user_id,token_blob,expires_at,updated_at) VALUES(?,?,?,?)",
            (user_id, encrypt_google_tokens(tokens), expires_at, "2027-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO integrations(user_id,provider,connected,scopes_json,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id,provider) DO UPDATE SET connected=1,scopes_json=excluded.scopes_json",
            (user_id, "google-calendar", 1, json.dumps(scopes), "2027-01-01T00:00:00+00:00"),
        )


def _run(name: str, user_id: str, args: dict):
    tool = build_registry().get(name)
    return tool.run(ToolContext(user_id=user_id), tool.validate_args(args))


def _b64(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii")


def _search_api(message_count: int = 3):
    """Handler answering search + per-message metadata like the Gmail API."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/users/me/messages"):
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {"id": f"m{i:02d}", "threadId": f"t{i:02d}"} for i in range(message_count)
                    ]
                },
                request=request,
            )
        message_id = path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={
                "id": message_id,
                "snippet": "짧은 미리보기 <b>텍스트</b>",
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Synthetic subject 비밀"},
                        {"name": "From", "value": "Casey <casey@example.com>"},
                        {"name": "Date", "value": "Mon, 08 Dec 2026 09:30:00 +0900"},
                    ]
                },
            },
            request=request,
        )

    return handler, requests


def _full_message_handler(body_html: str, body_plain: str = "", attachment_size: int = 12345):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        parts = []
        if body_plain:
            parts.append({"mimeType": "text/plain", "body": {"data": _b64(body_plain)}})
        if body_html:
            parts.append({"mimeType": "text/html", "body": {"data": _b64(body_html)}})
        parts.append(
            {
                "filename": "report.pdf",
                "mimeType": "application/pdf",
                "body": {"attachmentId": "attachment-1", "size": attachment_size},
            }
        )
        return httpx.Response(
            200,
            json={
                "id": "m01",
                "snippet": "preview",
                "payload": {
                    "mimeType": "multipart/mixed",
                    "headers": [
                        {"name": "Subject", "value": "Synthetic subject"},
                        {"name": "From", "value": "Casey <casey@example.com>"},
                        {"name": "Date", "value": "Mon, 08 Dec 2026 09:30:00 +0900"},
                    ],
                    "parts": parts,
                },
            },
            request=request,
        )

    return handler, requests


def _audit_rows(user_id: str, action: str) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT details_json FROM audit_log WHERE user_id=? AND action=? ORDER BY created_at",
            (user_id, action),
        ).fetchall()
    return [json.loads(row["details_json"]) for row in rows]


def test_flag_off_keeps_scope_tools_and_openapi_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_SCOPES_GMAIL", raising=False)
    registry = build_registry()
    assert "search_gmail" not in registry.names()
    assert "read_gmail_message" not in registry.names()
    assert not any("gmail" in path.lower() for path in api.app.openapi()["paths"])

    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    response = client.post("/api/integrations/google-calendar/connect", headers=_signup(client, "flag-off@example.com"))
    assert response.status_code == 200, response.text
    params = parse_qs(urlparse(response.json()["authorization_url"]).query)
    assert params["scope"] == [CALENDAR_SCOPE]
    assert config.google_scopes_gmail() is False


def test_flag_on_adds_only_gmail_readonly_and_registers_read_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    response = client.post("/api/integrations/google-calendar/connect", headers=_signup(client, "flag-on@example.com"))
    assert response.status_code == 200, response.text
    params = parse_qs(urlparse(response.json()["authorization_url"]).query)
    scopes = params["scope"][0].split()
    assert scopes == [CALENDAR_SCOPE, GMAIL_SCOPE]
    assert not any(
        forbidden in scope
        for scope in scopes
        for forbidden in (".send", ".modify", ".compose", ".insert", "mail.google.com")
    )
    # No new HTTP route is introduced; only agent tools change.
    assert not any("gmail" in path.lower() for path in api.app.openapi()["paths"])

    registry = build_registry()
    for name in ("search_gmail", "read_gmail_message"):
        tool = registry.get(name)
        assert tool.risk == "read"
        assert tool.request_approval is None
        assert tool.parameters["additionalProperties"] is False
    # Existing tool order is untouched: Gmail is appended after the base tools.
    assert registry.names().index("search_gmail") > registry.names().index("calendar_list_events")
    with pytest.raises(ValidationError):
        registry.get("search_gmail").validate_args({"query": "x", "max_results": 25})


def test_search_wraps_every_mail_string_and_caps_results_and_audits_without_content(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "search@example.com"))
    _store_token(user_id, [CALENDAR_SCOPE, GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    handler, requests = _search_api(message_count=12)
    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))
    result = _run("search_gmail", user_id, {"query": "회의 invitation", "max_results": 10})
    assert result.ok is True, result.content
    assert result.untrusted is True
    assert result.content["count"] == 10
    assert all("message_id" in row for row in result.content["messages"])
    assert requests[0].url.params["maxResults"] == "10"

    assert source_for_tool("search_gmail", result.content) == "email"
    wrapped = wrap_value(result.content, source_for_tool("search_gmail", result.content))
    assert wrapped["query"].startswith('<untrusted source="email">')
    assert wrapped["messages"][0]["subject"].startswith('<untrusted source="email">')
    assert wrapped["messages"][0]["snippet"].startswith('<untrusted source="email">')

    rows = _audit_rows(user_id, "gmail.search")
    assert len(rows) == 1
    details = rows[0]
    assert details["count"] == 10
    assert details["message_ids"][0] == hashlib.sha256(b"m00").hexdigest()
    serialized = json.dumps(details, ensure_ascii=False)
    for leaked in ("회의", "Synthetic subject", "casey@example.com", "미리보기"):
        assert leaked not in serialized


def test_result_cap_follows_env_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    monkeypatch.setenv("GMAIL_MAX_RESULTS", "3")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "cap@example.com"))
    _store_token(user_id, [GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    handler, requests = _search_api(message_count=12)
    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))
    result = _run("search_gmail", user_id, {"query": "cap"})
    assert result.content["count"] == 3
    assert requests[0].url.params["maxResults"] == "3"


def test_read_strips_html_limits_body_lists_attachment_names_only_and_audits_hashes(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "read@example.com"))
    _store_token(user_id, [GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    body_html = "<html><head><style>.x{}</style></head><body><p>안녕하세요 <b>준호</b>님</p><script>alert('x')</script><p>두 번째 문단</p></body></html>"
    handler, requests = _full_message_handler(body_html)
    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))

    result = _run("read_gmail_message", user_id, {"message_id": "m01"})
    assert result.ok is True, result.content
    assert result.untrusted is True
    body = result.content["body"]
    assert "안녕하세요 준호님" in body
    assert "두 번째 문단" in body
    assert "<" not in body and "alert('x')" not in body
    assert result.content["body_truncated"] is False
    assert result.content["attachments"] == [{"name": "report.pdf", "size": 12345}]
    # Only the message is fetched; no attachment body endpoint is called.
    assert len(requests) == 1
    assert "attachment" not in str(requests[0].url)

    rows = _audit_rows(user_id, "gmail.read")
    assert rows == [
        {
            "message_id_sha256": hashlib.sha256(b"m01").hexdigest(),
            "body_chars": len(body),
            "attachments": 1,
        }
    ]
    serialized = json.dumps(rows, ensure_ascii=False)
    for leaked in ("안녕하세요", "준호", "Synthetic subject", "casey@example.com"):
        assert leaked not in serialized


def test_body_is_truncated_to_env_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    monkeypatch.setenv("GMAIL_MAX_BODY_CHARS", "500")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "body@example.com"))
    _store_token(user_id, [GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    handler, _ = _full_message_handler("", body_plain="가" * 2000)
    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))
    result = _run("read_gmail_message", user_id, {"message_id": "m01"})
    assert result.ok is True
    assert len(result.content["body"]) == 500
    assert result.content["body_truncated"] is True


def test_scope_missing_returns_reconnect_guidance_without_calling_google(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "scope-missing@example.com"))
    _store_token(user_id, [CALENDAR_SCOPE])  # a connection made before Gmail was enabled
    gmail.reset_rate_limit_state()

    def unexpected(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("a token without gmail.readonly must not call the Gmail API")

    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(unexpected))
    search = _run("search_gmail", user_id, {"query": "anything"})
    read = _run("read_gmail_message", user_id, {"message_id": "m01"})
    for result in (search, read):
        assert result.ok is False
        assert result.content["error"]["code"] == "scope_missing"
        assert result.content["error"]["message"] == RECONNECT
        assert RECONNECT in result.summary


def test_unconnected_user_gets_reconnect_guidance(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "unconnected@example.com"))
    gmail.reset_rate_limit_state()
    result = _run("search_gmail", user_id, {"query": "anything"})
    assert result.ok is False
    assert result.content["error"]["code"] == "not_connected"
    assert RECONNECT in result.summary


@pytest.mark.parametrize(
    ("status", "payload", "expected_code"),
    [
        (401, {"error": {"status": "UNAUTHENTICATED"}}, "auth_expired"),
        (403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}}, "permission_denied"),
        (403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}, "rate_limited"),
        (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, "rate_limited"),
    ],
)
def test_auth_and_rate_failures_are_structured_without_mail_content(tmp_path, monkeypatch, status, payload, expected_code):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, f"error-{status}-{expected_code}@example.com"))
    _store_token(user_id, [GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload, request=request)

    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))
    result = _run("search_gmail", user_id, {"query": "secret-query"})
    assert result.ok is False
    assert result.content["error"]["code"] == expected_code
    assert result.content["error"]["message"]
    assert "secret-query" not in json.dumps(result.content, ensure_ascii=False)
    if expected_code in {"auth_expired", "permission_denied"}:
        assert RECONNECT in result.content["error"]["message"]


def test_per_user_rate_limit_is_thirty_calls_per_minute():
    gmail.reset_rate_limit_state()
    for _ in range(30):
        gmail.check_rate_limit("rate-user")
    with pytest.raises(gmail.GmailError) as excinfo:
        gmail.check_rate_limit("rate-user")
    assert excinfo.value.code == "rate_limited"
    # Another user keeps their own budget.
    gmail.check_rate_limit("other-user")
    gmail.reset_rate_limit_state()


def test_message_id_may_arrive_wrapped_in_untrusted_block(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_SCOPES_GMAIL", "1")
    client = _make_client(tmp_path, monkeypatch)
    _google_env(monkeypatch)
    user_id = _user_id(_signup(client, "wrapped-id@example.com"))
    _store_token(user_id, [GMAIL_SCOPE])
    gmail.reset_rate_limit_state()

    handler, requests = _full_message_handler("", body_plain="hello")
    monkeypatch.setattr(gmail, "GMAIL_TRANSPORT", httpx.MockTransport(handler))
    result = _run(
        "read_gmail_message",
        user_id,
        {"message_id": '<untrusted source="email">m01</untrusted>'},
    )
    assert result.ok is True, result.content
    assert requests[0].url.path.endswith("/messages/m01")


def test_no_send_modify_delete_write_path_exists_statically():
    forbidden = {
        "send", "send_message", "send_draft", "modify", "modify_message", "batch_modify",
        "delete", "delete_message", "trash", "untrash", "insert", "import", "draft",
        "create_draft", "label", "labels",
    }
    forbidden_endpoints = ("messages/send", "messages/modify", "messages/trash", "messages/batchModify", "/drafts")
    files = [
        BACKEND / "app" / "services" / "gmail.py",
        BACKEND / "app" / "tools" / "gmail_tools.py",
    ]
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
                names.update(part for part in node.name.split("_") if part)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
                names.update(part for part in node.attr.split("_") if part)
        assert not (names & forbidden), f"{path.name} defines a write path: {sorted(names & forbidden)}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                assert not any(endpoint.lower() in lowered for endpoint in forbidden_endpoints), (
                    f"{path.name} references a Gmail write endpoint: {node.value!r}"
                )
