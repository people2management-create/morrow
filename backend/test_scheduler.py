from __future__ import annotations

import json
import multiprocessing
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main as api
from app import config
from app.database import get_db, init_db
from app.services import scheduler as scheduler_module
from app.services.approvals import approve_approval
from app.services.scheduler import (
    ScheduleSpec,
    SchedulerService,
    _next_run_at,
    create_schedule,
    delete_schedule,
    list_notifications,
    mark_notification_read,
)
from app.shared import iso_now
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


BASE = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)


def _wait_for_schedule_delete(result_pipe=None):
    time.sleep(60)


def _database(tmp_path, monkeypatch, users: tuple[tuple[str, str], ...] = (("owner", "owner@example.com"),)):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "scheduler.sqlite3")
    monkeypatch.delenv("SCHEDULER_ENABLED", raising=False)
    init_db()
    with get_db() as conn:
        for user_id, email in users:
            conn.execute(
                "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
                (user_id, email, "test-hash", iso_now()),
            )


def _recurring(user_id: str, *, name: str = "반복 작업", now: datetime = BASE):
    return create_schedule(
        user_id,
        {
            "name": name,
            "prompt": "테스트 실행 내용을 확인해줘",
            "cron_expr": "*/15 * * * *",
            "timezone": "Asia/Seoul",
        },
        now=now,
    )


def _service(
    now: datetime,
    executor,
    *,
    enabled: bool = True,
    agent_mode: str = "auto",
    missed_policy: str = "skip",
    daily_max_runs: int = 20,
    tick_seconds: int = 30,
    timeout: int = 1,
):
    return SchedulerService(
        clock=lambda: now,
        executor=executor,
        enabled=lambda: enabled,
        agent_mode=lambda: agent_mode,
        missed_policy=lambda: missed_policy,
        tick_seconds=lambda: tick_seconds,
        run_timeout_seconds=lambda: timeout,
        daily_max_runs=lambda: daily_max_runs,
    )


def _completed(executor_calls: list[str], schedule, cancel_event):
    executor_calls.append(schedule["id"])
    return {
        "conversation_id": None,
        "answer": "테스트 완료",
        "tool_events": [],
    }


def test_scheduler_is_off_by_default_and_cron_uses_named_timezone(monkeypatch):
    monkeypatch.delenv("SCHEDULER_ENABLED", raising=False)
    assert config.scheduler_enabled() is False

    next_at = _next_run_at(
        {"cron_expr": "0 10 * * *", "timezone": "Asia/Seoul"},
        BASE,
    )
    assert next_at == "2026-12-08T01:00:00.000000Z"

    with pytest.raises(ValueError, match="최소 15분"):
        ScheduleSpec(
            name="너무 잦은 실행",
            prompt="실행해줘",
            cron_expr="*/5 * * * *",
            timezone="Asia/Seoul",
        )
    with pytest.raises(ValueError, match="비어 있을 수 없습니다"):
        ScheduleSpec(
            name="   ",
            prompt="실행해줘",
            run_at=BASE + timedelta(hours=1),
        )


def test_missed_skip_and_agent_off_are_audited_without_running(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _recurring("owner")
    calls: list[str] = []

    missed = _service(
        BASE + timedelta(minutes=30),
        lambda row, event: _completed(calls, row, event),
        missed_policy="skip",
    )
    assert missed.tick(startup=True) == 1
    assert calls == []

    # The next due occurrence is skipped without invoking the executor when agent mode is off.
    off_time = BASE + timedelta(minutes=45)
    off = _service(
        off_time,
        lambda row, event: _completed(calls, row, event),
        agent_mode="off",
    )
    assert off.tick() == 1
    assert calls == []

    with get_db() as conn:
        statuses = [row[0] for row in conn.execute(
            "SELECT status FROM schedule_runs WHERE schedule_id=? ORDER BY scheduled_for",
            (schedule["id"],),
        )]
        actions = [row[0] for row in conn.execute(
            "SELECT action FROM audit_log WHERE user_id='owner' ORDER BY created_at"
        )]
    assert statuses == ["skipped", "skipped"]
    assert "scheduler.missed_skipped" in actions
    assert "scheduler.skipped_agent_off" in actions


def test_run_once_after_restart_advances_next_run_and_prevents_duplicate(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _recurring("owner")
    calls: list[str] = []
    now = BASE + timedelta(minutes=20)
    service = _service(
        now,
        lambda row, event: _completed(calls, row, event),
        missed_policy="run_once",
    )

    assert service.tick(startup=True) == 1
    assert service.tick(startup=True) == 0
    assert calls == [schedule["id"]]
    with get_db() as conn:
        runs = conn.execute(
            "SELECT status,scheduled_for FROM schedule_runs WHERE schedule_id=?",
            (schedule["id"],),
        ).fetchall()
        stored = conn.execute("SELECT next_run_at FROM schedules WHERE id=?", (schedule["id"],)).fetchone()
    assert len(runs) == 1 and runs[0]["status"] == "completed"
    assert stored["next_run_at"] > "2026-12-08T00:20:00.000000Z"


def test_daily_cap_is_per_user_and_survives_schedule_deletion(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    first = _recurring("owner", name="첫 번째")
    second = _recurring("owner", name="두 번째")
    calls: list[str] = []
    now = BASE + timedelta(minutes=15)
    service = _service(
        now,
        lambda row, event: _completed(calls, row, event),
        daily_max_runs=1,
    )

    assert service.tick() == 2
    assert len(calls) == 1
    with get_db() as conn:
        rows = conn.execute(
            "SELECT schedule_id,status FROM schedule_runs WHERE schedule_id IN (?,?)",
            (first["id"], second["id"]),
        ).fetchall()
        completed_id = next(row["schedule_id"] for row in rows if row["status"] == "completed")
        assert {row["status"] for row in rows} == {"completed", "skipped"}
        assert conn.execute(
            "SELECT run_count FROM schedule_daily_usage WHERE user_id='owner' AND utc_day='2026-12-08'"
        ).fetchone()[0] == 1

    # Deleting the successful schedule removes its history but not the daily usage counter.
    delete_schedule("owner", completed_id)
    third = _recurring("owner", name="세 번째")
    assert service.tick() == 1
    assert calls == [completed_id]
    with get_db() as conn:
        status = conn.execute(
            "SELECT status FROM schedule_runs WHERE schedule_id=?",
            (third["id"],),
        ).fetchone()[0]
        assert status == "skipped"
        assert conn.execute(
            "SELECT run_count FROM schedule_daily_usage WHERE user_id='owner' AND utc_day='2026-12-08'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE schedule_id=? AND title='예약 실행 한도 도달'",
            (third["id"],),
        ).fetchone()[0] == 1


def test_approval_pending_run_creates_in_app_notification(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _recurring("owner")
    service = _service(
        BASE + timedelta(minutes=15),
        lambda row, event: {
            "conversation_id": None,
            "answer": "외부 변경이 필요합니다.",
            "tool_events": [{"status": "approval_pending", "approval": {"approval_id": "pending-1"}}],
        },
    )

    assert service.tick() == 1
    notices = list_notifications("owner")
    assert len(notices) == 1
    assert notices[0]["title"] == "예약 작업 완료"
    assert "승인 대기 중" in notices[0]["body"]
    assert notices[0]["schedule_id"] == schedule["id"]
    assert notices[0]["conversation_id"] is None


def test_create_schedule_tool_waits_for_approval_then_saves_only_after_approval(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    tool = build_registry().get("create_schedule")
    assert tool.risk == "write"
    assert tool.request_approval is not None
    args = tool.validate_args({
        "name": "아침 브리핑",
        "prompt": "오늘 일정과 읽지 않은 문서를 요약해줘",
        "cron_expr": "0 8 * * *",
        "timezone": "Asia/Seoul",
    })
    proposed = tool.request_approval(ToolContext(user_id="owner"), args)
    assert proposed.ok is True
    assert proposed.approval_kind == "schedule.create"

    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM schedules WHERE user_id='owner'").fetchone()[0] == 0
        approval = conn.execute("SELECT status,payload_json FROM approvals WHERE id=?", (proposed.approval_id,)).fetchone()
    assert approval["status"] == "pending"
    payload = json.loads(approval["payload_json"])
    assert "오늘 일정과 읽지 않은 문서를 요약해줘" in payload["title"]

    approved = approve_approval(str(proposed.approval_id), {"id": "owner"})
    replay = approve_approval(str(proposed.approval_id), {"id": "owner"})
    assert approved["status"] == "approved"
    assert replay["idempotent_replay"] is True
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM schedules WHERE user_id='owner'").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM approvals WHERE id=?", (proposed.approval_id,)).fetchone()[0] == "approved"


def test_kill_switch_and_user_ownership_for_run_now(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _recurring("owner")
    calls: list[str] = []
    disabled = _service(
        BASE,
        lambda row, event: _completed(calls, row, event),
        enabled=False,
    )
    assert disabled.tick() == 0
    with pytest.raises(HTTPException) as exc_info:
        disabled.run_now("owner", schedule["id"])
    assert exc_info.value.status_code == 503
    assert calls == []

    enabled = _service(
        BASE + timedelta(minutes=1),
        lambda row, event: _completed(calls, row, event),
        enabled=True,
        agent_mode="auto",
    )
    with pytest.raises(HTTPException) as not_owner:
        enabled.run_now("another-user", schedule["id"])
    assert not_owner.value.status_code == 404
    assert calls == []


def test_run_now_request_id_is_idempotent_across_retries(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    schedule = _recurring("owner")
    calls: list[str] = []
    request_id = "manual-request-retry-0001"
    first = _service(
        BASE + timedelta(minutes=1),
        lambda row, event: _completed(calls, row, event),
    ).run_now("owner", schedule["id"], request_id)
    retry = _service(
        BASE + timedelta(minutes=2),
        lambda row, event: _completed(calls, row, event),
    ).run_now("owner", schedule["id"], request_id)

    assert first["status"] == retry["status"] == "completed"
    assert first["id"] == retry["id"]
    assert calls == [schedule["id"]]
    with get_db() as conn:
        assert conn.execute(
            "SELECT run_count FROM schedule_daily_usage WHERE user_id='owner' AND utc_day='2026-12-08'"
        ).fetchone()[0] == 1


def test_worker_timeout_terminates_child_process():
    with pytest.raises(TimeoutError, match="실행 시간 제한"):
        scheduler_module._run_killable_worker(
            "timeout-test",
            _wait_for_schedule_delete,
            (),
            timeout_seconds=1,
        )

    assert "timeout-test" not in scheduler_module._ACTIVE_WORKERS
    assert not any(child.name.startswith("schedule-worker-timeout") for child in multiprocessing.active_children())


def test_schedule_api_is_user_scoped_and_delete_cleans_runs_notifications(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "scheduler-api.sqlite3")
    monkeypatch.setenv("SCHEDULER_ENABLED", "1")
    monkeypatch.setenv("AGENT_MODE", "off")
    monkeypatch.setattr(scheduler_module, "start_scheduler", lambda: False)
    monkeypatch.setattr(scheduler_module, "stop_scheduler", lambda: None)
    init_db()
    client = TestClient(api.app)

    owner_signup = client.post("/api/auth/signup", json={"email": "owner@example.com", "password": "correct-horse-42"})
    other_signup = client.post("/api/auth/signup", json={"email": "other@example.com", "password": "correct-horse-42"})
    assert owner_signup.status_code == other_signup.status_code == 200
    owner_headers = {"Authorization": f"Bearer {owner_signup.json()['token']}"}
    other_headers = {"Authorization": f"Bearer {other_signup.json()['token']}"}
    run_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()

    created = client.post("/api/schedules", headers=owner_headers, json={
        "name": "사용자 예약",
        "prompt": "읽기 전용 테스트 작업",
        "run_at": run_at,
        "timezone": "Asia/Seoul",
    })
    assert created.status_code == 200, created.text
    schedule_id = created.json()["id"]
    assert client.get("/api/schedules", headers=other_headers).json() == []
    assert client.patch(f"/api/schedules/{schedule_id}", headers=other_headers, json={"enabled": False}).status_code == 404
    assert client.delete(f"/api/schedules/{schedule_id}", headers=other_headers).status_code == 404
    assert client.post(f"/api/schedules/{schedule_id}/run-now", headers=other_headers).status_code == 404

    skipped = client.post(f"/api/schedules/{schedule_id}/run-now", headers=owner_headers)
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["status"] == "skipped"
    retry_key = "api-run-now-request-0001"
    first_retry = client.post(
        f"/api/schedules/{schedule_id}/run-now",
        headers=owner_headers,
        json={"request_id": retry_key},
    )
    second_retry = client.post(
        f"/api/schedules/{schedule_id}/run-now",
        headers=owner_headers,
        json={"request_id": retry_key},
    )
    assert first_retry.status_code == second_retry.status_code == 200
    assert first_retry.json()["id"] == second_retry.json()["id"]
    assert client.get("/api/notifications", headers=other_headers).json() == []

    with get_db() as conn:
        conn.execute(
            "INSERT INTO schedule_runs(id,schedule_id,status,scheduled_for,finished_at) VALUES(?,?,?,?,?)",
            ("api-run", schedule_id, "completed", iso_now(), iso_now()),
        )
        conn.execute(
            "INSERT INTO notifications(id,user_id,schedule_id,schedule_run_id,title,body,created_at) VALUES(?,?,?,?,?,?,?)",
            ("api-notice", owner_signup.json()["user"]["id"], schedule_id, "api-run", "테스트 알림", "확인 필요", iso_now()),
        )
    assert client.get("/api/notifications", headers=owner_headers).json()[0]["id"] == "api-notice"
    assert client.post("/api/notifications/api-notice/read", headers=other_headers).status_code == 404
    marked = client.post("/api/notifications/api-notice/read", headers=owner_headers)
    assert marked.status_code == 200 and marked.json()["read_at"]

    worker = multiprocessing.get_context("spawn").Process(target=_wait_for_schedule_delete)
    worker.start()
    try:
        with scheduler_module._ACTIVE_WORKERS_LOCK:
            scheduler_module._ACTIVE_WORKERS[schedule_id] = worker
        deleted = client.delete(f"/api/schedules/{schedule_id}", headers=owner_headers)
        assert deleted.status_code == 200
        assert not worker.is_alive()
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=5)
        with scheduler_module._ACTIVE_WORKERS_LOCK:
            scheduler_module._ACTIVE_WORKERS.pop(schedule_id, None)
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM schedule_runs WHERE schedule_id=?", (schedule_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM notifications WHERE schedule_id=?", (schedule_id,)).fetchone()[0] == 0
    assert client.get("/api/schedules", headers=owner_headers).json() == []


def test_user_schedule_limit_is_enforced(tmp_path, monkeypatch):
    _database(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "scheduler_max_per_user", lambda: 1)
    _recurring("owner", name="첫 번째")
    with pytest.raises(HTTPException) as exc_info:
        _recurring("owner", name="두 번째")
    assert exc_info.value.status_code == 429
