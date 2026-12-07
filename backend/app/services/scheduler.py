from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from croniter import croniter

from app import config
from app.database import get_db
from app.shared import audit, iso_now

logger = logging.getLogger("morrow.scheduler")

Clock = Callable[[], datetime]
Executor = Callable[[str, str, str], str]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime, timezone_name: str) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=ZoneInfo(timezone_name))
    return value


def next_occurrence(cron_expr: str | None, run_at: str | None, timezone_name: str, now: datetime) -> datetime | None:
    """Calculate the next occurrence in UTC without relying on machine local time."""
    zone = ZoneInfo(timezone_name)
    current = _aware(now, timezone_name).astimezone(zone)
    if run_at:
        candidate = datetime.fromisoformat(run_at.replace("Z", "+00:00"))
        candidate = _aware(candidate, timezone_name).astimezone(zone)
        return candidate.astimezone(timezone.utc) if candidate > current else None
    if not cron_expr or not croniter.is_valid(cron_expr):
        raise ValueError("cron 표현식이 올바르지 않습니다.")
    return croniter(cron_expr, current).get_next(datetime).astimezone(timezone.utc)


def _next_after(schedule: dict[str, Any], current: datetime) -> datetime | None:
    zone_name = schedule.get("timezone") or "Asia/Seoul"
    if schedule.get("cron_expr"):
        zone = ZoneInfo(zone_name)
        base = current.astimezone(zone)
        return croniter(schedule["cron_expr"], base).get_next(datetime).astimezone(timezone.utc)
    return next_occurrence(None, schedule.get("run_at"), zone_name, current)


def _conversation_and_messages(user_id: str, name: str, prompt: str) -> tuple[str, str]:
    conversation_id = uuid.uuid4().hex
    message_id = uuid.uuid4().hex
    now = iso_now()
    with get_db() as conn:
        conn.execute("INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)", (conversation_id, user_id, name[:200], now, now))
        conn.execute("INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)", (message_id, conversation_id, "user", prompt, now))
    return conversation_id, message_id


def default_executor(user_id: str, prompt: str, conversation_id: str) -> str:
    """Run the existing agent loop; approval-gated tools remain pending by design."""
    from app.services.agent_loop import run_agent_loop
    from app.tools.base import ToolContext
    from app.shared import model_configured
    if not model_configured() or config.agent_mode() != "auto":
        raise RuntimeError("무인 실행에는 AGENT_MODE=auto와 모델 설정이 필요합니다.")
    events = list(run_agent_loop(
        [{"role": "user", "content": prompt}],
        ToolContext(user_id=user_id, conversation_id=conversation_id),
        stream=False,
    ))
    completed = next((event.get("data") for event in reversed(events) if event.get("event") == "complete"), None)
    answer = str((completed or {}).get("answer") or "예약 작업을 완료했지만 답변을 만들지 못했습니다.")
    with get_db() as conn:
        conn.execute("INSERT INTO messages(id,conversation_id,role,content,created_at) VALUES(?,?,?,?,?)", (uuid.uuid4().hex, conversation_id, "assistant", answer, iso_now()))
        conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (iso_now(), conversation_id))
    return answer


def execute_schedule(schedule_id: str, *, now: datetime | None = None, executor: Executor | None = None) -> dict[str, Any]:
    """Claim one due schedule atomically, execute it, and create an in-app notification."""
    current = now or utc_now()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        if not row or not row["enabled"] or row["next_run_at"] is None:
            return {"status": "skipped", "reason": "not_due"}
        due = datetime.fromisoformat(row["next_run_at"].replace("Z", "+00:00"))
        if due > current.astimezone(timezone.utc):
            return {"status": "skipped", "reason": "not_due"}
        run_id = uuid.uuid4().hex
        next_run = _next_after(dict(row), current)
        conn.execute("UPDATE schedules SET last_run_at=?,next_run_at=? WHERE id=?", (current.astimezone(timezone.utc).isoformat(timespec="seconds"), next_run.isoformat(timespec="seconds") if next_run else None, schedule_id))
        conn.execute("INSERT INTO schedule_runs(id,schedule_id,status,started_at) VALUES(?,?,?,?)", (run_id, schedule_id, "running", current.astimezone(timezone.utc).isoformat(timespec="seconds")))
    executor_fn = executor or default_executor
    conversation_id = None
    try:
        conversation_id, _ = _conversation_and_messages(row["user_id"], row["name"], row["prompt"])
        answer = executor_fn(row["user_id"], row["prompt"], conversation_id)
        with get_db() as conn:
            conn.execute("UPDATE schedule_runs SET status='completed',conversation_id=?,finished_at=? WHERE id=?", (conversation_id, iso_now(), run_id))
            conn.execute("INSERT INTO notifications(id,user_id,schedule_run_id,title,body,read,created_at) VALUES(?,?,?,?,?,?,?)", (uuid.uuid4().hex, row["user_id"], run_id, row["name"], answer[:4000], 0, iso_now()))
            audit(conn, row["user_id"], "scheduler.completed", {"schedule_id": schedule_id, "run_id": run_id})
        return {"status": "completed", "run_id": run_id, "conversation_id": conversation_id, "answer": answer}
    except Exception as exc:
        with get_db() as conn:
            conn.execute("UPDATE schedule_runs SET status='failed',conversation_id=?,error=?,finished_at=? WHERE id=?", (conversation_id, type(exc).__name__, iso_now(), run_id))
            conn.execute("INSERT INTO notifications(id,user_id,schedule_run_id,title,body,read,created_at) VALUES(?,?,?,?,?,?,?)", (uuid.uuid4().hex, row["user_id"], run_id, row["name"], "예약 작업을 실행하지 못했습니다. 승인 대기 또는 설정을 확인해 주세요.", 0, iso_now()))
            audit(conn, row["user_id"], "scheduler.failed", {"schedule_id": schedule_id, "run_id": run_id, "error": type(exc).__name__})
        return {"status": "failed", "run_id": run_id, "error": type(exc).__name__}


class Scheduler:
    def __init__(self, *, clock: Clock = utc_now, executor: Executor | None = None, sleep: Callable[[float], None] | None = None) -> None:
        self.clock = clock
        self.executor = executor
        self.sleep = sleep or threading.Event().wait
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _apply_missed_policy(self, now: datetime) -> None:
        if config.scheduler_missed_policy() != "skip":
            return
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=?", (now.isoformat(timespec="seconds"),)).fetchall()
            for row in rows:
                following = _next_after(dict(row), now)
                conn.execute("UPDATE schedules SET next_run_at=?,updated_at=? WHERE id=?", (following.isoformat(timespec="seconds") if following else None, iso_now(), row["id"]))
                audit(conn, row["user_id"], "scheduler.missed_skipped", {"schedule_id": row["id"]})

    def _tick(self) -> None:
        if not config.scheduler_enabled():
            return
        if config.agent_mode() != "auto":
            with get_db() as conn:
                rows = conn.execute("SELECT DISTINCT user_id FROM schedules WHERE enabled=1").fetchall()
                for row in rows:
                    audit(conn, row["user_id"], "scheduler.skipped_agent_off", {"agent_mode": config.agent_mode()})
            return
        now = self.clock().astimezone(timezone.utc)
        self._apply_missed_policy(now)
        with get_db() as conn:
            ids = [row["id"] for row in conn.execute("SELECT id FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=?", (now.isoformat(timespec="seconds"),)).fetchall()]
        for schedule_id in ids:
            execute_schedule(schedule_id, now=now, executor=self.executor)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("scheduler tick failed")
            self.sleep(config.scheduler_tick_seconds())

    def start(self) -> bool:
        if not config.scheduler_enabled() or self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="morrow-scheduler", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None

_scheduler = Scheduler()
def start_scheduler() -> bool:
    return _scheduler.start()
def stop_scheduler() -> None:
    _scheduler.stop()
