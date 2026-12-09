from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import main as api
from app import config, create_app
from app.channels.service import allow_user_message, complete_pairing, create_pairing_code, process_update
from app.channels.telegram import TelegramAPIError, TelegramAdapter
from app.database import get_db, init_db
from app.shared import iso_now, new_session, utc_now
from app.routers import channels as channel_routes
from scripts import telegram_poll


TEST_BOT_TOKEN = "123456:synthetic-test-token"
TEST_WEBHOOK_SECRET = "synthetic-webhook-secret"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _update(chat_id: int, text: str, *, chat_type: str = "private", sender_id: int | None = None) -> dict:
    return {
        "update_id": 1,
        "message": {
            "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": sender_id if sender_id is not None else chat_id},
            "text": text,
        },
    }


def _fake_telegram(app_public_url: str = "https://app.example.net"):
    sent: list[dict] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        sent.append({"path": request.url.path, "payload": json.loads(request.content)})
        return httpx.Response(200, json={"ok": True, "result": {}}, request=request)

    client = httpx.Client(transport=httpx.MockTransport(dispatch))
    adapter = TelegramAdapter(
        TEST_BOT_TOKEN,
        client=client,
        app_public_url=app_public_url,
    )
    return adapter, client, sent


@pytest.fixture

def channel_context(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "channels.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    for key in (
        "CHANNELS_ENABLED",
        "TELEGRAM_MODE",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_WEBHOOK_SECRET",
        "CHANNEL_PAIRING_CODE_TTL_SECONDS",
        "CHANNEL_RATE_LIMIT_PER_MINUTE",
        "APP_PUBLIC_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    init_db()
    tokens: dict[str, str] = {}
    with get_db() as conn:
        for user_id in ("owner", "other"):
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, f"{user_id}@example.com", "test-hash", iso_now()),
            )
            tokens[user_id] = new_session(conn, user_id)
    client = TestClient(create_app())
    return {"client": client, "tokens": tokens}


def test_channels_are_hidden_by_default_and_readiness_never_discloses_secrets(channel_context, monkeypatch):
    client = channel_context["client"]
    owner = _auth(channel_context["tokens"]["owner"])
    response = client.get("/api/channels/status", headers=owner)
    assert response.status_code == 404

    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    status, detail = config.channels_readiness()
    assert status == "WARN"
    assert TEST_BOT_TOKEN not in detail
    assert "주소" in detail


def test_pairing_code_is_hashed_one_time_and_links_only_the_owner(channel_context, monkeypatch):
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    client = channel_context["client"]
    owner = _auth(channel_context["tokens"]["owner"])
    other = _auth(channel_context["tokens"]["other"])

    issued = client.post("/api/channels/pairing", headers=owner)
    assert issued.status_code == 200, issued.text
    code = issued.json()["code"]
    with get_db() as conn:
        row = conn.execute("SELECT user_id,code_hash FROM channel_pairing_codes").fetchone()
        assert row["user_id"] == "owner"
        assert row["code_hash"] == hashlib.sha256(code.encode("utf-8")).hexdigest()
        assert code not in row["code_hash"]

    adapter, http_client, sent = _fake_telegram()
    try:
        process_update(adapter, _update(7001001, f"/pair {code}"))
        assert sent[-1]["payload"]["text"] == "텔레그램이 웹 앱과 연결되었습니다."
        with get_db() as conn:
            link = conn.execute(
                "SELECT user_id,telegram_chat_id,conversation_id FROM channel_links"
            ).fetchone()
            assert link["user_id"] == "owner"
            assert link["telegram_chat_id"] == "7001001"
            conversation = conn.execute(
                "SELECT title,user_id FROM conversations WHERE id=?", (link["conversation_id"],)
            ).fetchone()
            assert conversation["title"] == "텔레그램 대화"
            assert conversation["user_id"] == "owner"
            assert conn.execute("SELECT COUNT(*) FROM channel_pairing_codes").fetchone()[0] == 0
    finally:
        http_client.close()

    status = client.get("/api/channels/status", headers=owner)
    assert status.status_code == 200
    assert status.json()["bot_configured"] is True
    assert len(status.json()["links"]) == 1
    assert "7001001" not in status.text
    assert TEST_BOT_TOKEN not in status.text
    link_id = status.json()["links"][0]["id"]
    assert client.delete(f"/api/channels/links/{link_id}", headers=other).status_code == 404
    assert client.delete(f"/api/channels/links/{link_id}", headers=owner).status_code == 204
    assert client.get("/api/channels/status", headers=owner).json()["links"] == []


def test_expired_and_reused_pairing_codes_are_rejected(channel_context, monkeypatch):
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    code = create_pairing_code("owner")["code"]
    expired = (utc_now() - timedelta(seconds=1)).isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute("UPDATE channel_pairing_codes SET expires_at=?", (expired,))

    adapter, http_client, sent = _fake_telegram()
    try:
        process_update(adapter, _update(7001002, f"/pair {code}"))
        assert "유효하지 않거나 만료" in sent[-1]["payload"]["text"]
        assert complete_pairing(code, "7001003") == "invalid"
        with get_db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM channel_links").fetchone()[0] == 0
    finally:
        http_client.close()


def test_unpaired_senders_and_group_messages_are_ignored_without_echo_or_identifiers(channel_context, monkeypatch, caplog):
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    adapter, http_client, sent = _fake_telegram()
    try:
        with caplog.at_level(logging.DEBUG, logger="morrow.channels"):
            process_update(adapter, _update(7002001, "private message must not be logged"))
            process_update(adapter, _update(7002002, "group message", chat_type="group"))
        assert sent == []
        assert "7002001" not in caplog.text
        assert "private message must not be logged" not in caplog.text
        assert "group message" not in caplog.text
    finally:
        http_client.close()


def test_linked_private_message_uses_chat_path_and_approval_sends_only_web_link(channel_context, monkeypatch):
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    code = create_pairing_code("owner")["code"]
    assert complete_pairing(code, "7003001") == "linked"
    adapter, http_client, sent = _fake_telegram("https://app.example.net")
    chat_calls: list[tuple[str, str]] = []

    def fake_send_chat(payload, user):
        chat_calls.append((payload.content, user["id"]))
        return {"message": {"content": "일반 응답"}}

    monkeypatch.setattr("app.routers.chat.send_chat", fake_send_chat)
    try:
        process_update(adapter, _update(7003001, "테스트 질문"))
        assert chat_calls == [("테스트 질문", "owner")]
        assert sent[-1]["payload"]["text"] == "일반 응답"

        def approval_response(payload, user):
            return {
                "message": {
                    "content": "이 도구 내용은 텔레그램으로 보내면 안 됩니다.",
                    "tool_events": [
                        {
                            "status": "approval_pending",
                            "approval": {"status": "pending", "preview": {"label": "private preview"}},
                        }
                    ],
                }
            }

        monkeypatch.setattr("app.routers.chat.send_chat", approval_response)
        process_update(adapter, _update(7003001, "승인 테스트"))
        approval_text = sent[-1]["payload"]["text"]
        assert "https://app.example.net" in approval_text
        assert "이 도구 내용" not in approval_text
        assert "private preview" not in approval_text
    finally:
        http_client.close()


def test_channel_rate_limit_is_per_user_and_uses_a_rolling_minute(monkeypatch):
    monkeypatch.setenv("CHANNEL_RATE_LIMIT_PER_MINUTE", "2")
    user_id = "rate-limit-test-user"
    assert allow_user_message(user_id, now=100.0)
    assert allow_user_message(user_id, now=120.0)
    assert not allow_user_message(user_id, now=159.0)
    assert allow_user_message(user_id, now=160.1)


def test_telegram_adapter_only_accepts_private_direct_text_and_masks_token(caplog):
    token = "987654:synthetic-token-to-redact"
    captured: list[str] = []

    def fail(request: httpx.Request) -> httpx.Response:
        captured.append(str(request.url))
        return httpx.Response(500, json={"description": token}, request=request)

    client = httpx.Client(transport=httpx.MockTransport(fail))
    adapter = TelegramAdapter(token, client=client, app_public_url="https://user:pass@app.example.net/path?secret=1")
    try:
        assert adapter.approval_link is None
        assert adapter.parse_update(_update(7004001, "hello")) is not None
        assert adapter.parse_update(_update(7004002, "group", chat_type="supergroup")) is None
        assert adapter.parse_update(_update(7004003, "sender mismatch", sender_id=7004004)) is None

        with caplog.at_level(logging.DEBUG, logger="httpx"):
            with pytest.raises(TelegramAPIError) as error:
                adapter.send_message("7004001", "hello")
        assert token not in str(error.value)
        assert token not in caplog.text
        assert "/bot[REDACTED]/sendMessage" in caplog.text
        assert any(token in url for url in captured)
    finally:
        client.close()


def test_webhook_requires_mode_and_secret_and_does_not_echo_credentials(channel_context, monkeypatch):
    client = channel_context["client"]
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_MODE", "webhook")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)
    calls: list[dict] = []
    monkeypatch.setattr(channel_routes, "process_update", lambda adapter, payload: calls.append(payload))

    denied = client.post(
        "/api/channels/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
        json={"update_id": 1},
    )
    assert denied.status_code == 403
    assert TEST_WEBHOOK_SECRET not in denied.text
    assert TEST_BOT_TOKEN not in denied.text
    assert calls == []

    accepted = client.post(
        "/api/channels/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": TEST_WEBHOOK_SECRET},
        json={"update_id": 2},
    )
    assert accepted.status_code == 200, accepted.text
    assert calls == [{"update_id": 2}]
    assert TEST_BOT_TOKEN not in accepted.text


def test_readiness_check_passes_when_disabled_and_warns_when_token_or_app_url_missing(monkeypatch):
    monkeypatch.delenv("CHANNELS_ENABLED", raising=False)
    assert config.channels_readiness() == ("PASS", "비활성 (기본 off)")
    monkeypatch.setenv("CHANNELS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.delenv("APP_PUBLIC_URL", raising=False)
    status, detail = config.channels_readiness()
    assert status == "WARN"
    assert "주소" in detail
    assert TEST_BOT_TOKEN not in detail


def test_polling_worker_uses_one_fake_transport_and_advances_update_offset(monkeypatch):
    class FakePollAdapter:
        def __init__(self):
            self.offsets: list[int | None] = []
            self.batches = [[{"update_id": 7}, {"update_id": 10}], []]

        def get_updates(self, *, offset, timeout_seconds):
            self.offsets.append(offset)
            assert timeout_seconds == 30
            return self.batches.pop(0)

    adapter = FakePollAdapter()
    handled: list[int] = []
    stop_checks = 0

    def stop_after_two_polls():
        nonlocal stop_checks
        stop_checks += 1
        return stop_checks > 2

    monkeypatch.setattr(telegram_poll, "process_update", lambda current, update: handled.append(update["update_id"]))
    telegram_poll.run_polling(adapter, stop_requested=stop_after_two_polls)
    assert handled == [7, 10]
    assert adapter.offsets == [None, 11]


def test_polling_worker_retries_with_generic_logs_and_default_off_avoids_adapter(monkeypatch, caplog):
    class FlakyPollAdapter:
        def __init__(self):
            self.calls = 0

        def get_updates(self, *, offset, timeout_seconds):
            self.calls += 1
            if self.calls == 1:
                raise TelegramAPIError("synthetic secret must not reach logs")
            return []

    adapter = FlakyPollAdapter()
    sleeps: list[float] = []
    checks = 0

    def stop_after_retry():
        nonlocal checks
        checks += 1
        return checks > 2

    with caplog.at_level(logging.DEBUG, logger="morrow.channels.poll"):
        telegram_poll.run_polling(adapter, stop_requested=stop_after_retry, sleep=sleeps.append)
    assert adapter.calls == 2
    assert sleeps == [2.0]
    assert "synthetic secret" not in caplog.text

    monkeypatch.setattr(config, "channels_enabled", lambda: False)
    monkeypatch.setattr(telegram_poll, "TelegramAdapter", lambda: pytest.fail("adapter must not be constructed"))
    assert telegram_poll.main() == 0
