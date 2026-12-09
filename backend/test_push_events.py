"""D1-push-live: delivery tuning, the test push endpoint and event pushes.

No real push service is contacted: ``_send_webpush`` (or ``pywebpush.webpush``) is
replaced, and the clock is injected so the 30-second cooldown, the dedupe window and
the hourly cap can be checked without waiting.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import background_tasks, push_events
from app.services import push as push_service
from app.services.approvals import insert_approval
from app.shared import iso_now, new_session


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _subscription_keys(seed: int = 1) -> dict[str, str]:
    public_point = bytes([4]) + bytes((seed + index) % 256 for index in range(64))
    return {"p256dh": _b64url(public_point), "auth": _b64url(bytes([seed]) * 16)}


def _activate_push(monkeypatch) -> None:
    monkeypatch.setenv("PUSH_ENABLED", "1")
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private-key-for-encryption")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.com")


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _subscribe(client: TestClient, token: str, endpoint: str, seed: int = 1) -> None:
    response = client.post(
        "/api/push/subscribe",
        headers=_headers(token),
        json={"endpoint": endpoint, "keys": _subscription_keys(seed)},
    )
    assert response.status_code == 200, response.text


@pytest.fixture
def push_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "push_events.sqlite3")
    monkeypatch.setenv("AUTH_ALLOW_BEARER", "1")
    for name in (
        "PUSH_ENABLED",
        "VAPID_PUBLIC_KEY",
        "VAPID_PRIVATE_KEY",
        "VAPID_SUBJECT",
        "PUSH_TTL_SECONDS",
        "PUSH_URGENCY",
        "PUSH_EVENTS_ENABLED",
        "PUSH_EVENT_DEDUPE_SECONDS",
        "PUSH_EVENT_MAX_PER_HOUR",
    ):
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
    push_service._test_sent_at.clear()
    push_events.reset_state()
    return SimpleNamespace(client=TestClient(api.app), tokens=tokens)


def _capture(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    def fake(subscription_info, *, data, private_key, subject, ttl, urgency):
        sent.append(
            {
                "endpoint": subscription_info["endpoint"],
                "payload": json.loads(data),
                "ttl": ttl,
                "urgency": urgency,
            }
        )
        return None

    monkeypatch.setattr(push_service, "_send_webpush", fake)
    return sent


class _ProviderFailure(Exception):
    def __init__(self, status_code: int):
        super().__init__("synthetic provider failure")
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code)


def _insert_pending_task(user_id: str, title: str = "합성 작업 제목") -> str:
    task_id = "task-" + user_id
    with get_db() as conn:
        conn.execute(
            "INSERT INTO background_tasks(id,user_id,title,prompt,status,created_at,updated_at) "
            "VALUES(?,?,?,?,'queued',?,?)",
            (task_id, user_id, title, "합성 작업 지시", iso_now(), iso_now()),
        )
    return task_id


# --- delivery settings -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0", 0), ("120", 120), ("2419200", 2419200), ("2419201", 86400), ("-1", 86400), ("abc", 86400), ("", 86400)],
)
def test_ttl_setting_falls_back_to_the_default_outside_its_range(monkeypatch, raw, expected):
    monkeypatch.setenv("PUSH_TTL_SECONDS", raw)
    assert config.push_ttl_seconds() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("very-low", "very-low"),
        ("LOW", "low"),
        ("high", "high"),
        ("normal", "normal"),
        ("urgent", "normal"),
        ("", "normal"),
    ],
)
def test_urgency_setting_rejects_unknown_values(monkeypatch, raw, expected):
    monkeypatch.setenv("PUSH_URGENCY", raw)
    assert config.push_urgency() == expected


def test_webpush_call_carries_the_configured_ttl_and_urgency(push_env, monkeypatch):
    import pywebpush

    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_TTL_SECONDS", "600")
    monkeypatch.setenv("PUSH_URGENCY", "high")
    _subscribe(push_env.client, push_env.tokens["owner"], "https://push.example.net/v1/device")
    calls: list[dict] = []

    def fake_webpush(subscription_info, *, data, vapid_private_key, vapid_claims, timeout, ttl, headers):
        calls.append({"ttl": ttl, "urgency": headers.get("Urgency"), "payload": json.loads(data)})
        return None

    monkeypatch.setattr(pywebpush, "webpush", fake_webpush)
    with get_db() as conn:
        push_service.send_notification(conn, "owner", "예약 작업 완료")

    assert calls == [{"ttl": 600, "urgency": "high", "payload": {"title": "예약 작업 완료"}}]


# --- POST /api/push/test -----------------------------------------------------


def test_test_push_requires_login(push_env):
    assert push_env.client.post("/api/push/test").status_code == 401


def test_test_push_is_refused_when_push_is_disabled(push_env, monkeypatch):
    response = push_env.client.post("/api/push/test", headers=_headers(push_env.tokens["owner"]))
    assert response.status_code == 503
    assert "비활성화" in response.json()["detail"]


def test_test_push_without_a_subscription_is_a_structured_error(push_env, monkeypatch):
    _activate_push(monkeypatch)
    sent = _capture(monkeypatch)
    response = push_env.client.post("/api/push/test", headers=_headers(push_env.tokens["owner"]))
    assert response.status_code == 404
    assert "구독" in response.json()["detail"]
    assert sent == []


def test_test_push_reaches_only_the_callers_own_subscription(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    _subscribe(client, tokens["other"], "https://push.example.net/v1/other")
    sent = _capture(monkeypatch)

    response = client.post("/api/push/test", headers=_headers(tokens["owner"]))

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "sent": 1, "failed": 0}
    assert [item["endpoint"] for item in sent] == ["https://push.example.net/v1/owner"]
    assert sent[0]["payload"] == {"title": push_service._TEST_TITLE}
    assert sent[0]["ttl"] == 86400
    assert sent[0]["urgency"] == "normal"


def test_test_push_is_limited_to_once_every_thirty_seconds(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    sent = _capture(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(push_service, "_clock", lambda: now[0])

    assert client.post("/api/push/test", headers=_headers(tokens["owner"])).status_code == 200
    limited = client.post("/api/push/test", headers=_headers(tokens["owner"]))
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert len(sent) == 1

    now[0] += 31
    assert client.post("/api/push/test", headers=_headers(tokens["owner"])).status_code == 200
    assert len(sent) == 2


def test_test_push_audits_counts_without_endpoints_or_keys(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    _capture(monkeypatch)

    assert client.post("/api/push/test", headers=_headers(tokens["owner"])).status_code == 200

    with get_db() as conn:
        rows = conn.execute("SELECT details_json FROM audit_log WHERE action='push.test'").fetchall()
    assert len(rows) == 1
    details = json.loads(rows[0]["details_json"])
    assert details == {"sent": 1, "failed": 0}
    assert "push.example.net" not in rows[0]["details_json"]


def test_test_push_reports_a_provider_failure_and_keeps_the_subscription(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")

    def fail(*args, **kwargs):
        raise _ProviderFailure(503)

    monkeypatch.setattr(push_service, "_send_webpush", fail)
    now = [1000.0]
    monkeypatch.setattr(push_service, "_clock", lambda: now[0])

    response = client.post("/api/push/test", headers=_headers(tokens["owner"]))
    assert response.status_code == 502
    assert "보내지 못했습니다" in response.json()["detail"]
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 1
        row = conn.execute("SELECT details_json FROM audit_log WHERE action='push.test'").fetchone()
    assert json.loads(row["details_json"]) == {"sent": 0, "failed": 1}


def test_test_push_deletes_a_subscription_the_provider_reports_gone(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")

    def gone(*args, **kwargs):
        raise _ProviderFailure(410)

    monkeypatch.setattr(push_service, "_send_webpush", gone)
    now = [1000.0]
    monkeypatch.setattr(push_service, "_clock", lambda: now[0])

    assert client.post("/api/push/test", headers=_headers(tokens["owner"])).status_code == 502
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0


def test_test_push_follows_the_same_csrf_rule_as_other_writes(push_env, monkeypatch):
    client = push_env.client
    client.post(
        "/api/auth/signup",
        json={"email": "cookie-user@example.com", "password": "correct-horse-42"},
    )
    _activate_push(monkeypatch)
    response = client.post("/api/push/test")
    assert response.status_code == 403
    assert "CSRF" in response.json()["detail"]


# --- event pushes ------------------------------------------------------------


def _approval(user_id: str) -> str:
    with get_db() as conn:
        return insert_approval(
            conn,
            user_id,
            "calendar.create",
            {
                "title": "합성 일정 제목",
                "starts_at": "2026-12-10T10:00:00+09:00",
                "ends_at": "2026-12-10T11:00:00+09:00",
            },
            conversation_id=None,
        )


def test_events_stay_silent_while_the_flag_is_off(push_env, monkeypatch):
    _activate_push(monkeypatch)
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    sent = _capture(monkeypatch)
    task_id = _insert_pending_task("owner")

    assert _approval("owner")
    background_tasks._finish(
        user_id="owner", task_id=task_id, outcome={"status": "completed", "answer": "합성 답변"}
    )

    assert sent == []


def test_approval_pending_pushes_one_generic_high_urgency_notice(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    sent = _capture(monkeypatch)

    approval_id = _approval("owner")

    assert approval_id
    assert len(sent) == 1
    assert sent[0]["urgency"] == "high"
    assert sent[0]["payload"] == {
        "title": push_events.APPROVAL_PENDING_TITLE,
        "tag": "morrow-approval-pending",
    }
    serialized = json.dumps(sent[0]["payload"], ensure_ascii=False)
    for forbidden in ("calendar.create", "합성 일정 제목", approval_id):
        assert forbidden not in serialized


def test_background_task_finish_pushes_a_generic_title_only(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    monkeypatch.setenv("PUSH_URGENCY", "low")
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    sent = _capture(monkeypatch)
    task_id = _insert_pending_task("owner", title="합성 작업 제목")

    result = background_tasks._finish(
        user_id="owner", task_id=task_id, outcome={"status": "completed", "answer": "SYNTHETIC_ANSWER_BODY"}
    )

    assert result["status"] == "completed"
    assert len(sent) == 1
    assert sent[0]["urgency"] == "low"
    assert sent[0]["payload"] == {
        "title": "백그라운드 작업이 끝났습니다",
        "tag": "morrow-background-task",
    }
    serialized = json.dumps(sent[0]["payload"], ensure_ascii=False)
    assert "합성 작업 제목" not in serialized
    assert "SYNTHETIC_ANSWER_BODY" not in serialized


def test_events_dedupe_within_the_window_and_respect_the_hourly_cap(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    sent = _capture(monkeypatch)
    now = [5000.0]
    monkeypatch.setattr(push_events, "_clock", lambda: now[0])

    assert _approval("owner")
    now[0] += 10
    assert _approval("owner")
    assert len(sent) == 1, "the same kind inside the dedupe window must collapse"

    now[0] += 60
    assert _approval("owner")
    assert len(sent) == 2

    monkeypatch.setenv("PUSH_EVENT_MAX_PER_HOUR", "2")
    monkeypatch.setenv("PUSH_EVENT_DEDUPE_SECONDS", "0")
    push_events.reset_state()
    task_ids = []
    for index in range(3):
        task_id = f"task-cap-{index}"
        with get_db() as conn:
            conn.execute(
                "INSERT INTO background_tasks(id,user_id,title,prompt,status,created_at,updated_at) "
                "VALUES(?,?,?,?,'queued',?,?)",
                (task_id, "owner", f"합성 캡 작업 {index}", "지시", iso_now(), iso_now()),
            )
        task_ids.append(task_id)
    now[0] += 1
    for task_id in task_ids:
        background_tasks._finish(user_id="owner", task_id=task_id, outcome={"status": "completed", "answer": ""})
        now[0] += 1

    assert len(sent) == 4, "the third task push must be dropped by the hourly cap"


def test_event_push_failure_never_breaks_the_approval_or_the_task(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    _subscribe(push_env.client, push_env.tokens["owner"], "https://push.example.net/v1/owner")
    task_id = _insert_pending_task("owner")

    def explode(*args, **kwargs):
        raise RuntimeError("synthetic transport failure")

    monkeypatch.setattr(push_service, "_send_webpush", explode)
    assert _approval("owner")
    result = background_tasks._finish(
        user_id="owner", task_id=task_id, outcome={"status": "failed", "error": "synthetic error"}
    )
    assert result["status"] == "failed"

    monkeypatch.setattr(
        push_service, "send_event_notification", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    push_events.reset_state()
    assert _approval("owner")


def test_test_and_event_paths_share_one_delivery_function(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    client, tokens = push_env.client, push_env.tokens
    _subscribe(client, tokens["owner"], "https://push.example.net/v1/owner")
    dispatched: list[str] = []

    def fake_deliver(conn, user_id, payload, *, urgency):
        dispatched.append(payload)
        return (1, 0)

    monkeypatch.setattr(push_service, "_deliver", fake_deliver)

    assert client.post("/api/push/test", headers=_headers(tokens["owner"])).json()["sent"] == 1
    assert _approval("owner") is not None

    assert len(dispatched) == 2, "the test push and the event push must use the same sender"


def test_event_push_deletes_a_subscription_the_provider_reports_gone(push_env, monkeypatch):
    _activate_push(monkeypatch)
    monkeypatch.setenv("PUSH_EVENTS_ENABLED", "1")
    _subscribe(push_env.client, push_env.tokens["owner"], "https://push.example.net/v1/owner")

    def gone(*args, **kwargs):
        raise _ProviderFailure(404)

    monkeypatch.setattr(push_service, "_send_webpush", gone)
    assert _approval("owner")
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0
