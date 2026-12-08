"""Scheduler preflight: lightweight conditions evaluated before a run wakes the agent."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import main as api
from app import config
from app.database import get_db, init_db
from app.services import scheduler as scheduler_module
from app.services.preflight import PreflightObservation, PreflightOutcome, PreflightSpec, evaluate
from app.services.scheduler import SchedulerService, create_schedule, get_schedule, update_schedule
from app.shared import iso_now

BASE = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
PROBE = {
    "kind": "http",
    "url": "https://status.example.test/feed",
    "expect_status": [200],
    "body_contains": "release",
}


def _database(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "preflight.sqlite3")
    monkeypatch.delenv("SCHEDULER_ENABLED", raising=False)
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            ("owner", "owner@example.com", "test-hash", iso_now()),
        )


def _schedule(preflight: dict | None = None, *, now: datetime = BASE):
    payload = {
        "name": "릴리스 감시",
        "prompt": "릴리스 노트가 바뀌었는지 확인해줘",
        "cron_expr": "*/15 * * * *",
        "timezone": "Asia/Seoul",
    }
    if preflight is not None:
        payload["preflight"] = preflight
    return create_schedule("owner", payload, now=now)


def _service(now: datetime, calls: list[str], *, evaluator=None, enabled: bool = True, preflight_enabled=True):
    def executor(schedule, cancel_event):
        calls.append(schedule["id"])
        return {"conversation_id": None, "answer": "실행됨", "tool_events": []}

    return SchedulerService(
        clock=lambda: now,
        executor=executor,
        enabled=lambda: True,
        agent_mode=lambda: "auto",
        missed_policy=lambda: "skip",
        tick_seconds=lambda: 30,
        run_timeout_seconds=lambda: 5,
        daily_max_runs=lambda: 20,
        preflight_enabled=lambda: preflight_enabled,
        preflight_evaluator=evaluator,
    )


def _skip_outcome(spec, previous, *, now=None):
    return PreflightOutcome(
        decision="skip",
        reason="preflight_unchanged",
        message="프리플라이트 결과가 지난 실행과 같아 실행을 건너뛰었습니다.",
        state={"status": 200, "digest": "abc123", "observed_at": "2026-12-08T00:15:00+00:00"},
    )


def test_preflight_spec_rejects_unsafe_or_malformed_targets():
    with pytest.raises(ValidationError):
        PreflightSpec(url="ftp://example.test/feed")
    with pytest.raises(ValidationError):
        PreflightSpec(url="https://user:secret@example.test/feed")
    with pytest.raises(ValidationError):
        PreflightSpec(url="https://example.test/feed", expect_status=[42])
    with pytest.raises(ValidationError):
        PreflightSpec(url="https://example.test/feed", json_field="a..b")
    spec = PreflightSpec(url="https://example.test/feed", expect_status=[200, 204, 200])
    assert spec.expect_status == [200, 204]


def test_schedule_stores_preflight_and_returns_it_parsed(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    assert schedule["preflight"]["url"] == PROBE["url"]
    assert schedule["preflight_state"] is None
    stored = get_schedule("owner", schedule["id"])
    assert stored["preflight"]["body_contains"] == "release"


def test_updating_the_condition_resets_the_remembered_observation(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    with get_db() as conn:
        conn.execute(
            "UPDATE schedules SET preflight_state_json=?,last_preflight_at=? WHERE id=?",
            (json.dumps({"digest": "old"}), "2026-12-08T00:15:00.000000Z", schedule["id"]),
        )

    renamed = update_schedule("owner", schedule["id"], {"name": "이름만 변경"}, now=BASE + timedelta(minutes=5))
    assert renamed["preflight_state"]["digest"] == "old"

    changed = update_schedule(
        "owner", schedule["id"], {"preflight": {**PROBE, "url": "https://status.example.test/other"}}, now=BASE + timedelta(minutes=6)
    )
    assert changed["preflight"]["url"] == "https://status.example.test/other"
    assert changed["preflight_state"] is None
    assert changed["last_preflight_at"] is None

    removed = update_schedule("owner", schedule["id"], {"preflight": None}, now=BASE + timedelta(minutes=7))
    assert removed["preflight"] is None


def test_unchanged_condition_skips_the_run_and_advances_the_schedule(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    calls: list[str] = []
    service = _service(BASE + timedelta(minutes=15), calls, evaluator=_skip_outcome)

    assert service.tick() == 1
    assert calls == []
    with get_db() as conn:
        run = conn.execute(
            "SELECT status,error FROM schedule_runs WHERE schedule_id=?", (schedule["id"],)
        ).fetchone()
        stored = conn.execute(
            "SELECT preflight_state_json,next_run_at,last_preflight_at FROM schedules WHERE id=?", (schedule["id"],)
        ).fetchone()
        actions = [row[0] for row in conn.execute("SELECT action FROM audit_log WHERE user_id='owner'").fetchall()]
    assert run["status"] == "skipped"
    assert "건너뛰었습니다" in run["error"]
    assert json.loads(stored["preflight_state_json"])["digest"] == "abc123"
    assert stored["last_preflight_at"]
    assert stored["next_run_at"] > "2026-12-08T00:15:00.000000Z"
    assert "scheduler.preflight_skipped" in actions


def test_changed_condition_runs_and_records_the_new_observation(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    calls: list[str] = []

    def run_outcome(spec, previous, *, now=None):
        previous_digest = (previous or {}).get("digest")
        return PreflightOutcome(
            decision="run",
            reason="preflight_changed" if previous_digest else "preflight_first",
            state={"status": 200, "digest": "new-digest", "observed_at": "2026-12-08T00:15:00+00:00"},
        )

    assert _service(BASE + timedelta(minutes=15), calls, evaluator=run_outcome).tick() == 1
    assert calls == [schedule["id"]]
    with get_db() as conn:
        stored = conn.execute(
            "SELECT preflight_state_json,last_preflight_at FROM schedules WHERE id=?", (schedule["id"],)
        ).fetchone()
        status = conn.execute("SELECT status FROM schedule_runs WHERE schedule_id=?", (schedule["id"],)).fetchone()[0]
    assert json.loads(stored["preflight_state_json"])["digest"] == "new-digest"
    assert stored["last_preflight_at"]
    assert status == "completed"


def test_probe_failure_fails_open_and_the_run_still_happens(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    calls: list[str] = []

    def broken(spec, previous, *, now=None):
        raise TimeoutError("probe timed out")

    assert _service(BASE + timedelta(minutes=15), calls, evaluator=broken).tick() == 1
    assert calls == [schedule["id"]]


def test_preflight_can_be_disabled_and_manual_runs_bypass_it(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _schedule(PROBE)
    calls: list[str] = []
    evaluations: list[str] = []

    def tracking(spec, previous, *, now=None):
        evaluations.append("called")
        return _skip_outcome(spec, previous, now=now)

    disabled = _service(BASE + timedelta(minutes=15), calls, evaluator=tracking, preflight_enabled=False)
    assert disabled.tick() == 1
    assert calls == [schedule["id"]]
    assert evaluations == []

    calls.clear()
    manual = _service(BASE + timedelta(minutes=30), calls, evaluator=tracking)
    result = manual.run_now("owner", schedule["id"])
    assert result["status"] == "completed"
    assert calls == [schedule["id"]]
    assert evaluations == []


def test_evaluate_detects_change_status_text_and_errors_without_network():
    spec = PreflightSpec(url="https://example.test/feed", body_contains="release")
    seen = {"body": "release 1.0"}

    def observe(_spec):
        return PreflightObservation(status_code=200, value=seen["body"])

    first = evaluate(spec, None, observe=observe)
    assert first.decision == "run" and first.reason == "preflight_first"
    assert set(first.state or {}) == {"status", "digest", "observed_at"}

    unchanged = evaluate(spec, first.state, observe=observe)
    assert unchanged.skipped and unchanged.reason == "preflight_unchanged"

    seen["body"] = "release 1.1"
    changed = evaluate(spec, first.state, observe=observe)
    assert changed.decision == "run" and changed.reason == "preflight_changed"

    # A remembered digest does not matter when change detection is off.
    assert evaluate(PreflightSpec(url="https://example.test/feed", on_change=False), changed.state, observe=observe).decision == "run"

    missing_text = evaluate(spec, None, observe=lambda _spec: PreflightObservation(200, "nothing here"))
    assert missing_text.skipped and missing_text.reason == "preflight_condition"

    wrong_status = evaluate(
        PreflightSpec(url="https://example.test/feed", expect_status=[204]),
        None,
        observe=lambda _spec: PreflightObservation(500, ""),
    )
    assert wrong_status.skipped and wrong_status.reason == "preflight_status"
    assert wrong_status.state["status"] == 500

    def boom(_spec):
        raise ConnectionError("unreachable")

    failed = evaluate(spec, None, observe=boom)
    assert failed.decision == "run" and failed.reason == "preflight_error"


def test_private_probe_targets_are_refused_by_default_and_fail_open(tmp_path, monkeypatch):
    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    spec = PreflightSpec(url="http://127.0.0.1:9/probe")
    outcome = evaluate(spec, None)
    assert outcome.decision == "run"
    assert outcome.reason == "preflight_error"

    monkeypatch.setenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", "1")
    assert config.scheduler_preflight_allow_private() is True


def test_probe_connects_to_the_validated_address_with_host_and_sni_kept(monkeypatch):
    """One resolution feeds both the policy check and the connection (no rebinding window)."""
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    answers = {"status.example.test": "93.184.216.34"}
    lookups: list[tuple[str, int | None]] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        lookups.append((host, port))
        if host not in answers:
            raise OSError("no such host")
        return [(2, 1, 6, "", (answers[host], port or 0))]

    monkeypatch.setattr(preflight_module.socket, "getaddrinfo", fake_getaddrinfo)
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json={"latest": {"version": "1.0.1"}}, request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    observation = preflight_module._observe(
        PreflightSpec(url="https://status.example.test/feed?x=1", json_field="latest.version")
    )

    assert observation.status_code == 200
    assert observation.value == "1.0.1"
    assert seen["url"] == "https://93.184.216.34/feed?x=1"
    assert seen["host"] == "status.example.test"
    assert seen["sni"] == "status.example.test"
    # Exactly one lookup: the connection uses that answer instead of resolving again.
    assert lookups == [("status.example.test", None)]


def test_probe_ignores_a_rebinding_second_answer(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    answers = iter(["93.184.216.34", "10.1.2.3"])
    lookups: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        return [(2, 1, 6, "", (next(answers), port or 0))]

    monkeypatch.setattr(preflight_module.socket, "getaddrinfo", fake_getaddrinfo)
    connected: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        connected.append(request.url.host)
        return httpx.Response(204, request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    observation = preflight_module._observe(PreflightSpec(url="https://rebind.example/status"))

    assert observation.status_code == 204
    assert connected == ["93.184.216.34"]
    assert len(lookups) == 1


def test_plain_http_probe_pins_the_address_and_keeps_the_port_in_the_host_header(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    monkeypatch.setattr(
        preflight_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [(2, 1, 6, "", ("93.184.216.34", port or 0))],
    )
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, text="release 2.0", request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    observation = preflight_module._observe(
        PreflightSpec(url="http://status.example.test:8080/feed", body_contains="release")
    )

    assert observation.value == "release 2.0"
    assert seen["url"] == "http://93.184.216.34:8080/feed"
    assert seen["host"] == "status.example.test:8080"
    assert seen["sni"] is None


def test_a_literal_address_is_used_as_written_without_resolving(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.setenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", "1")

    def unexpected_lookup(*args, **kwargs):
        raise AssertionError("an address literal must not be resolved")

    monkeypatch.setattr(preflight_module.socket, "getaddrinfo", unexpected_lookup)
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    preflight_module._observe(PreflightSpec(url="http://127.0.0.1:8080/probe"))

    assert seen["url"] == "http://127.0.0.1:8080/probe"
    assert seen["host"] == "127.0.0.1:8080"
    assert seen["sni"] is None


def test_probe_tries_the_next_validated_address_when_the_first_cannot_connect(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    monkeypatch.setattr(
        preflight_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (10, 1, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port or 0, 0, 0)),
            (2, 1, 6, "", ("93.184.216.34", port or 0)),
        ],
    )
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.host)
        if request.url.host.startswith("2606"):
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(200, text="ok", request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    observation = preflight_module._observe(
        PreflightSpec(url="https://status.example.test/feed", body_contains="ok")
    )

    assert observation.value == "ok"
    assert attempts == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]


def test_a_name_resolving_to_a_private_address_fails_open_without_connecting(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    monkeypatch.setattr(
        preflight_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [(2, 1, 6, "", ("10.1.2.3", port or 0))],
    )
    connected: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        connected.append(str(request.url))
        return httpx.Response(200, request=request)

    monkeypatch.setattr(preflight_module, "PROBE_TRANSPORT", httpx.MockTransport(handler))
    spec = PreflightSpec(url="https://rebind.example/status")
    outcome = evaluate(spec, None)

    assert outcome.decision == "run"
    assert outcome.reason == "preflight_error"
    assert connected == []


def test_schedule_api_accepts_and_returns_a_preflight_condition(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "preflight-api.sqlite3")
    monkeypatch.setenv("SCHEDULER_ENABLED", "1")
    monkeypatch.setenv("AGENT_MODE", "off")
    monkeypatch.setattr(scheduler_module, "start_scheduler", lambda: False)
    monkeypatch.setattr(scheduler_module, "stop_scheduler", lambda: None)
    init_db()
    client = TestClient(api.app)
    signup = client.post("/api/auth/signup", json={"email": "preflight@example.com", "password": "correct-horse-42"})
    assert signup.status_code == 200, signup.text
    headers = {"Authorization": f"Bearer {signup.json()['token']}"}
    run_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()

    created = client.post(
        "/api/schedules",
        headers=headers,
        json={
            "name": "상태 감시",
            "prompt": "상태 페이지를 확인해줘",
            "run_at": run_at,
            "timezone": "Asia/Seoul",
            "preflight": PROBE,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["preflight"]["url"] == PROBE["url"]

    patched = client.patch(
        f"/api/schedules/{body['id']}",
        headers=headers,
        json={"preflight": {**PROBE, "body_contains": "updated"}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["preflight"]["body_contains"] == "updated"

    rejected = client.patch(
        f"/api/schedules/{body['id']}",
        headers=headers,
        json={"preflight": {"url": "ftp://example.test/feed"}},
    )
    assert rejected.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/health",
        "http://100.100.100.100/x",  # shared/CGNAT (tailnet) space
        "http://[::ffff:10.0.0.1]/x",
        "http://0.0.0.0/x",
        "http://service.internal/x",
    ],
)
def test_preflight_rejects_non_public_literal_targets(url, monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    with pytest.raises(ValueError):
        preflight_module._ensure_target_allowed(url)


def test_preflight_rejects_a_public_name_that_resolves_to_a_private_address(monkeypatch):
    from app.services import preflight as preflight_module

    monkeypatch.delenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", raising=False)
    answers = {"public.example": "93.184.216.34", "rebind.example": "10.1.2.3", "decimal.example": "127.0.0.1"}

    def fake_getaddrinfo(host, *args, **kwargs):
        if host not in answers:
            raise OSError("no such host")
        return [(2, 1, 6, "", (answers[host], 0))]

    monkeypatch.setattr(preflight_module.socket, "getaddrinfo", fake_getaddrinfo)
    preflight_module._ensure_target_allowed("https://public.example/status")
    for host in ("rebind.example", "decimal.example", "unknown.example"):
        with pytest.raises(ValueError):
            preflight_module._ensure_target_allowed(f"https://{host}/status")
    monkeypatch.setenv("SCHEDULER_PREFLIGHT_ALLOW_PRIVATE", "1")
    preflight_module._ensure_target_allowed("https://rebind.example/status")
