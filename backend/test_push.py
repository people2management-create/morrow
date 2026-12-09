from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import push as push_service
from app.services.scheduler import SchedulerService
from app.shared import iso_now, new_session


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _subscription_keys(seed: int = 1) -> dict[str, str]:
    public_point = bytes([4]) + bytes((seed + index) % 256 for index in range(64))
    auth_secret = bytes([seed]) * 16
    return {"p256dh": _b64url(public_point), "auth": _b64url(auth_secret)}


def _payload(endpoint: str = "https://push.example.net/v1/device", seed: int = 1) -> dict:
    return {"endpoint": endpoint, "keys": _subscription_keys(seed)}


def _activate_push(monkeypatch) -> None:
    monkeypatch.setenv("PUSH_ENABLED", "1")
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private-key-for-encryption")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.com")


def _headers(token: str, user_agent: str = "push-test-agent") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "User-Agent": user_agent}


@pytest.fixture

def push_context(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "push.sqlite3")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    for name in ("PUSH_ENABLED", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT"):
        monkeypatch.delenv(name, raising=False)
    init_db()
    tokens: dict[str, str] = {}
    with get_db() as conn:
        for user_id in ("owner", "other"):
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, f"{user_id}@example.com", "test-hash", iso_now()),
            )
            tokens[user_id] = new_session(conn, user_id)
    return {"client": TestClient(api.app), "tokens": tokens}


def test_push_config_and_subscribe_fail_closed_when_disabled_or_missing_keys(push_context, monkeypatch):
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.get("/api/push/config").json() == {"enabled": False, "vapid_public_key": None}
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 503

    monkeypatch.setenv("PUSH_ENABLED", "1")
    assert client.get("/api/push/config").json() == {"enabled": False, "vapid_public_key": None}
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 503
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0


def test_subscribe_duplicate_update_delete_and_account_isolation(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    other = push_context["tokens"]["other"]
    endpoint = "https://push.example.net/v1/device"
    original = _payload(endpoint, 1)
    updated = _payload(endpoint, 2)

    response = client.post("/api/push/subscribe", headers=_headers(owner, "first-agent"), json=original)
    assert response.status_code == 200
    assert endpoint not in response.text
    assert client.post("/api/push/subscribe", headers=_headers(owner, "updated-agent"), json=updated).status_code == 200

    with get_db() as conn:
        rows = conn.execute("SELECT * FROM push_subscriptions WHERE endpoint=?", (endpoint,)).fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["user_id"] == "owner"
        assert row["user_agent"] == "updated-agent"
        assert original["keys"]["p256dh"] not in row["keys_json"]
        assert original["keys"]["auth"] not in row["keys_json"]
        assert push_service._decrypt_keys(row["keys_json"]) == updated["keys"]

    assert client.post("/api/push/subscribe", headers=_headers(other), json=original).status_code == 409
    assert client.request(
        "DELETE", "/api/push/subscribe", headers=_headers(other), json={"endpoint": endpoint}
    ).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT user_id FROM push_subscriptions WHERE endpoint=?", (endpoint,)).fetchone()[0] == "owner"

    assert client.request(
        "DELETE", "/api/push/subscribe", headers=_headers(owner), json={"endpoint": endpoint}
    ).status_code == 200
    assert client.request(
        "DELETE", "/api/push/subscribe", headers=_headers(owner), json={"endpoint": endpoint}
    ).status_code == 200
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0


def test_subscription_rejects_insecure_and_loopback_endpoints(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload("http://push.example.net/device")).status_code == 422
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload("https://127.0.0.1/device")).status_code == 422


def test_successful_send_uses_title_only_and_updates_success_time(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 200
    sent: list[tuple[dict, dict, str, str, int, str]] = []

    def capture(subscription_info, *, data, private_key, subject, ttl, urgency):
        sent.append((subscription_info, json.loads(data), private_key, subject, ttl, urgency))
        return None

    monkeypatch.setattr(push_service, "_send_webpush", capture)
    with get_db() as conn:
        push_service.send_notification(conn, "owner", "예약 작업 완료")

    assert len(sent) == 1
    subscription_info, payload, private_key, subject, ttl, urgency = sent[0]
    assert subscription_info["endpoint"] == "https://push.example.net/v1/device"
    assert subscription_info["keys"] == _subscription_keys()
    assert payload == {"title": "예약 작업 완료"}
    assert private_key == "test-private-key-for-encryption"
    assert subject == "mailto:push@example.com"
    assert ttl == 86400
    assert urgency == "normal"
    with get_db() as conn:
        row = conn.execute("SELECT failure_count,last_success_at FROM push_subscriptions").fetchone()
        assert row["failure_count"] == 0
        assert row["last_success_at"]


class _FakePushFailure(Exception):
    def __init__(self, status_code: int):
        super().__init__("synthetic provider failure")
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code)


@pytest.mark.parametrize("status_code", [404, 410])
def test_gone_or_missing_subscription_is_removed(push_context, monkeypatch, status_code):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 200

    def fail(*args, **kwargs):
        raise _FakePushFailure(status_code)

    monkeypatch.setattr(push_service, "_send_webpush", fail)
    with get_db() as conn:
        push_service.send_notification(conn, "owner", "예약 작업 실패")
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0


def test_repeated_provider_failures_deactivate_subscription(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 200
    attempts = 0

    def fail(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise _FakePushFailure(503)

    monkeypatch.setattr(push_service, "_send_webpush", fail)
    for _ in range(push_service._FAILURE_LIMIT + 1):
        with get_db() as conn:
            push_service.send_notification(conn, "owner", "예약 작업 실패")

    with get_db() as conn:
        row = conn.execute("SELECT failure_count FROM push_subscriptions").fetchone()
        assert row["failure_count"] == push_service._FAILURE_LIMIT
    assert attempts == push_service._FAILURE_LIMIT


def test_scheduler_notification_survives_provider_failure_and_sends_no_body(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 200

    scheduled_for = "2026-12-08T00:00:00+00:00"
    started_at = scheduled_for
    with get_db() as conn:
        conn.execute(
            "INSERT INTO schedules(id,user_id,name,prompt,cron_expr,run_at,timezone,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("schedule-1", "owner", "synthetic schedule", "synthetic prompt", None, scheduled_for, "UTC", 1, iso_now(), iso_now()),
        )
        conn.execute(
            "INSERT INTO schedule_runs(id,schedule_id,status,scheduled_for,started_at) VALUES(?,?,?,?,?)",
            ("run-1", "schedule-1", "running", scheduled_for, started_at),
        )
        schedule = dict(conn.execute("SELECT * FROM schedules WHERE id='schedule-1'").fetchone())

    sent_payloads: list[dict] = []

    def fail(subscription_info, *, data, private_key, subject, ttl, urgency):
        sent_payloads.append(json.loads(data))
        raise _FakePushFailure(503)

    monkeypatch.setattr(push_service, "_send_webpush", fail)
    SchedulerService()._finish_run(
        "run-1",
        schedule,
        status="completed",
        now=datetime(2026, 12, 8, tzinfo=timezone.utc),
        error=None,
        result={"answer": "SYNTHETIC_NOTIFICATION_BODY"},
    )

    with get_db() as conn:
        run = conn.execute("SELECT status FROM schedule_runs WHERE id='run-1'").fetchone()
        notification = conn.execute("SELECT title,body FROM notifications WHERE schedule_run_id='run-1'").fetchone()
        failure_count = conn.execute("SELECT failure_count FROM push_subscriptions").fetchone()[0]
    assert run["status"] == "completed"
    assert notification["body"].endswith("SYNTHETIC_NOTIFICATION_BODY")
    assert sent_payloads == [{"title": "예약 작업 완료"}]
    assert "SYNTHETIC_NOTIFICATION_BODY" not in json.dumps(sent_payloads, ensure_ascii=False)
    assert failure_count == 1


def test_account_delete_cascades_and_migration_0018_is_idempotent(push_context, monkeypatch):
    _activate_push(monkeypatch)
    client = push_context["client"]
    owner = push_context["tokens"]["owner"]
    assert client.post("/api/push/subscribe", headers=_headers(owner), json=_payload()).status_code == 200

    migration = Path(config.APP_DIR) / "app" / "migrations" / "0018_push_subscriptions.sql"
    sql = migration.read_text(encoding="utf-8")
    with get_db() as conn:
        conn.executescript(sql)
        conn.executescript(sql)
        conn.execute("DELETE FROM users WHERE id='owner'")
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0
    init_db()
    init_db()
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=18").fetchone()[0] == 1


def test_vapid_key_generator_outputs_only_to_stdout(tmp_path, monkeypatch, capsys):
    from cryptography.hazmat.primitives import serialization
    from scripts import generate_vapid_keys

    public_key, private_der = generate_vapid_keys.generate_key_pair()
    public_bytes = base64.urlsafe_b64decode(public_key + "=" * (-len(public_key) % 4))
    private_bytes = base64.urlsafe_b64decode(private_der + "=" * (-len(private_der) % 4))
    private_object = serialization.load_der_private_key(private_bytes, password=None)
    assert len(public_bytes) == 65 and public_bytes[0] == 4
    assert private_object.curve.name == "secp256r1"

    monkeypatch.setattr(generate_vapid_keys, "generate_key_pair", lambda: ("public-value", "private-value"))
    monkeypatch.chdir(tmp_path)
    generate_vapid_keys.main()
    output = capsys.readouterr().out
    assert "VAPID_PUBLIC_KEY=public-value" in output
    assert "VAPID_PRIVATE_KEY=private-value" in output
    assert list(tmp_path.iterdir()) == []
