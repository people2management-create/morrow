from __future__ import annotations

import json
import logging
import multiprocessing
import queue
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import config
from app.database import get_db
from app.services import preflight as preflight_service
from app.services.preflight import PreflightOutcome, PreflightSpec
from app.services.push import send_notification as send_push_notification
from app.shared import audit, iso_now

logger = logging.getLogger("morrow.scheduler")
_ACTIVE_WORKERS_LOCK = threading.Lock()
_ACTIVE_WORKERS: dict[str, Any] = {}


def _terminate_worker_locked(schedule_id: str, expected: Any | None = None) -> None:
    worker = _ACTIVE_WORKERS.get(schedule_id)
    if worker is None or (expected is not None and worker is not expected):
        return
    if worker.pid is not None and worker.is_alive():
        worker.terminate()
        worker.join(timeout=2)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=2)
    if _ACTIVE_WORKERS.get(schedule_id) is worker:
        _ACTIVE_WORKERS.pop(schedule_id, None)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("시간대 정보가 포함된 시각이 필요합니다.")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _aware_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str | datetime) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return _aware_utc(parsed)


def _zone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("유효한 시간대 이름이 필요합니다.") from exc


def _validate_cron(expression: str, timezone_name: str, now: datetime) -> None:
    if not croniter.is_valid(expression):
        raise ValueError("cron 표현식이 올바르지 않습니다.")
    zone = _zone(timezone_name)
    iterator = croniter(expression, _aware_utc(now).astimezone(zone))
    previous = iterator.get_next(datetime)
    for _ in range(4):
        following = iterator.get_next(datetime)
        if (_aware_utc(following) - _aware_utc(previous)).total_seconds() < config.scheduler_min_interval_seconds():
            raise ValueError("반복 실행 간격은 최소 15분이어야 합니다.")
        previous = following


def _next_run_at(schedule: dict[str, Any], now: datetime) -> str | None:
    now_utc = _aware_utc(now)
    expression = schedule.get("cron_expr")
    if expression:
        zone = _zone(str(schedule.get("timezone") or "Asia/Seoul"))
        local_now = now_utc.astimezone(zone)
        next_local = croniter(str(expression), local_now).get_next(datetime)
        return _timestamp(next_local)
    run_at = schedule.get("run_at")
    if not run_at:
        return None
    scheduled = _parse_timestamp(run_at)
    return _timestamp(scheduled) if scheduled > now_utc else None


class ScheduleSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=1, max_length=4000)
    cron_expr: str | None = Field(default=None, min_length=1, max_length=100)
    run_at: datetime | None = None
    timezone: str = Field(default="Asia/Seoul", min_length=1, max_length=64)
    enabled: bool = True
    preflight: PreflightSpec | None = Field(
        default=None,
        description="실행 전에 평가할 경량 조건(HTTP 상태·본문·변화 여부). 없으면 매번 실행합니다.",
    )

    @model_validator(mode="after")
    def validate_schedule(self) -> "ScheduleSpec":
        if not self.name.strip() or not self.prompt.strip():
            raise ValueError("예약 이름과 요청 내용은 비어 있을 수 없습니다.")
        if bool(self.cron_expr) == (self.run_at is not None):
            raise ValueError("cron_expr 또는 run_at 중 하나만 지정해야 합니다.")
        _zone(self.timezone)
        if self.cron_expr:
            _validate_cron(self.cron_expr, self.timezone, _utc_now())
        elif self.run_at is None or self.run_at.tzinfo is None or self.run_at.utcoffset() is None:
            raise ValueError("run_at에는 시간대가 포함된 ISO 8601 시각이 필요합니다.")
        return self


def _row_dict(row: Any) -> dict[str, Any]:
    result = dict(row)
    result["enabled"] = bool(result.get("enabled"))
    raw_preflight = result.pop("preflight_json", None)
    if isinstance(raw_preflight, str):
        try:
            raw_preflight = json.loads(raw_preflight)
        except (TypeError, ValueError):
            raw_preflight = None
    result["preflight"] = raw_preflight if isinstance(raw_preflight, dict) else None
    raw_state = result.pop("preflight_state_json", None)
    if isinstance(raw_state, str):
        try:
            raw_state = json.loads(raw_state)
        except (TypeError, ValueError):
            raw_state = None
    result["preflight_state"] = raw_state if isinstance(raw_state, dict) else None
    return result


_SCHEDULE_COLUMNS = (
    "id,user_id,name,prompt,cron_expr,run_at,timezone,enabled,last_run_at,next_run_at,"
    "preflight_json,preflight_state_json,last_preflight_at,created_at,updated_at"
)


def get_schedule(user_id: str, schedule_id: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE id=? AND user_id=?",
            (schedule_id, user_id),
        ).fetchone()
    return _row_dict(row) if row else None


def insert_schedule(conn: Any, user_id: str, payload: ScheduleSpec | dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    spec = payload if isinstance(payload, ScheduleSpec) else ScheduleSpec.model_validate(payload)
    now_utc = _aware_utc(now or _utc_now())
    if spec.run_at is not None and _parse_timestamp(spec.run_at) < now_utc + timedelta(seconds=config.scheduler_min_interval_seconds()):
        raise ValueError("예약 시각은 현재 시각보다 최소 15분 뒤여야 합니다.")
    schedule_id = secrets.token_hex(16)
    now_text = _timestamp(now_utc)
    schedule = {
        "id": schedule_id,
        "user_id": str(user_id),
        "name": spec.name.strip(),
        "prompt": spec.prompt.strip(),
        "cron_expr": spec.cron_expr,
        "run_at": _timestamp(spec.run_at) if spec.run_at else None,
        "timezone": spec.timezone,
        "enabled": bool(spec.enabled),
    }
    preflight_payload = spec.preflight.model_dump(mode="json") if spec.preflight else None
    next_run = _next_run_at(schedule, now_utc)
    count = conn.execute("SELECT COUNT(*) FROM schedules WHERE user_id=?", (user_id,)).fetchone()[0]
    if count >= config.scheduler_max_per_user():
        raise HTTPException(status_code=429, detail="예약 작업의 사용자별 한도에 도달했습니다.")
    conn.execute(
        "INSERT INTO schedules(id,user_id,name,prompt,cron_expr,run_at,timezone,enabled,last_run_at,next_run_at,"
        "preflight_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            schedule_id, user_id, schedule["name"], schedule["prompt"], schedule["cron_expr"], schedule["run_at"],
            schedule["timezone"], int(schedule["enabled"]), None, next_run,
            json.dumps(preflight_payload, ensure_ascii=False) if preflight_payload else None, now_text, now_text,
        ),
    )
    audit(conn, str(user_id), "scheduler.schedule_created", {"schedule_id": schedule_id, "preflight": bool(preflight_payload)})
    row = conn.execute(
        f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE id=? AND user_id=?", (schedule_id, user_id),
    ).fetchone()
    return _row_dict(row) if row else schedule


def create_schedule(user_id: str, payload: ScheduleSpec | dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        result = insert_schedule(conn, user_id, payload, now=now)
    return result


def update_schedule(user_id: str, schedule_id: str, payload: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    current = get_schedule(user_id, schedule_id)
    if current is None:
        raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
    changes = dict(payload)
    if isinstance(changes.get("preflight"), PreflightSpec):
        changes["preflight"] = changes["preflight"].model_dump(mode="json")
    if "cron_expr" in changes and "run_at" not in changes and changes["cron_expr"] is not None:
        changes["run_at"] = None
    elif "run_at" in changes and "cron_expr" not in changes and changes["run_at"] is not None:
        changes["cron_expr"] = None
    merged = {
        key: current[key]
        for key in ("name", "prompt", "cron_expr", "run_at", "timezone", "enabled", "preflight")
    }
    merged.update(changes)
    if isinstance(merged.get("run_at"), str):
        merged["run_at"] = _parse_timestamp(merged["run_at"])
    spec = ScheduleSpec.model_validate(merged)
    now_utc = _aware_utc(now or _utc_now())
    if spec.run_at is not None and _parse_timestamp(spec.run_at) < now_utc + timedelta(seconds=config.scheduler_min_interval_seconds()):
        raise ValueError("예약 시각은 현재 시각보다 최소 15분 뒤여야 합니다.")
    schedule = {**current, **spec.model_dump(mode="python")}
    next_run = _next_run_at(schedule, now_utc)
    now_text = _timestamp(now_utc)
    preflight_payload = spec.preflight.model_dump(mode="json") if spec.preflight else None
    # A changed (or removed) condition invalidates the remembered observation.
    reset_preflight_state = "preflight" in changes and changes["preflight"] != current.get("preflight")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if reset_preflight_state:
            changed = conn.execute(
                "UPDATE schedules SET name=?,prompt=?,cron_expr=?,run_at=?,timezone=?,enabled=?,next_run_at=?,updated_at=?,"
                "preflight_json=?,preflight_state_json=NULL,last_preflight_at=NULL WHERE id=? AND user_id=?",
                (spec.name.strip(), spec.prompt.strip(), spec.cron_expr, _timestamp(spec.run_at) if spec.run_at else None, spec.timezone, int(spec.enabled), next_run, now_text,
                 json.dumps(preflight_payload, ensure_ascii=False) if preflight_payload else None, schedule_id, user_id),
            ).rowcount
        else:
            changed = conn.execute(
                "UPDATE schedules SET name=?,prompt=?,cron_expr=?,run_at=?,timezone=?,enabled=?,next_run_at=?,updated_at=?,"
                "preflight_json=? WHERE id=? AND user_id=?",
                (spec.name.strip(), spec.prompt.strip(), spec.cron_expr, _timestamp(spec.run_at) if spec.run_at else None, spec.timezone, int(spec.enabled), next_run, now_text,
                 json.dumps(preflight_payload, ensure_ascii=False) if preflight_payload else None, schedule_id, user_id),
            ).rowcount
        if not changed:
            raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
        audit(conn, str(user_id), "scheduler.schedule_updated", {"schedule_id": schedule_id, "preflight_reset": reset_preflight_state})
    return get_schedule(str(user_id), schedule_id) or schedule


def list_schedules(user_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE user_id=? ORDER BY enabled DESC,next_run_at IS NULL,next_run_at,id",
            (user_id,),
        ).fetchall()
        schedules = [_row_dict(row) for row in rows]
        for schedule in schedules:
            schedule["runs"] = [dict(row) for row in conn.execute(
                "SELECT id,status,conversation_id,error,scheduled_for,started_at,finished_at "
                "FROM schedule_runs WHERE schedule_id=? ORDER BY COALESCE(started_at,finished_at,scheduled_for) DESC LIMIT 5",
                (schedule["id"],),
            ).fetchall()]
    return schedules


def delete_schedule(user_id: str, schedule_id: str) -> None:
    with _ACTIVE_WORKERS_LOCK:
        with get_db() as conn:
            row = conn.execute("SELECT id FROM schedules WHERE id=? AND user_id=?", (schedule_id, user_id)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
        _terminate_worker_locked(schedule_id)
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT id FROM schedules WHERE id=? AND user_id=?", (schedule_id, user_id)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
            conn.execute("DELETE FROM schedules WHERE id=? AND user_id=?", (schedule_id, user_id))
            audit(conn, str(user_id), "scheduler.schedule_deleted", {"schedule_id": schedule_id})


def list_notifications(user_id: str, limit: int = 50) -> list[dict[str, Any]]:
    bounded = min(100, max(1, int(limit)))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id,schedule_id,schedule_run_id,title,body,conversation_id,read_at,created_at "
            "FROM notifications WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT ?",
            (user_id, bounded),
        ).fetchall()
    return [dict(row) for row in rows]


def mark_notification_read(user_id: str, notification_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id,schedule_id,schedule_run_id,title,body,conversation_id,read_at,created_at "
            "FROM notifications WHERE id=? AND user_id=?",
            (notification_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="알림을 찾을 수 없습니다.")
        read_at = row["read_at"] or _timestamp(now or _utc_now())
        conn.execute("UPDATE notifications SET read_at=? WHERE id=? AND user_id=?", (read_at, notification_id, user_id))
        audit(conn, str(user_id), "scheduler.notification_read", {"notification_id": notification_id})
        updated = conn.execute(
            "SELECT id,schedule_id,schedule_run_id,title,body,conversation_id,read_at,created_at FROM notifications WHERE id=?",
            (notification_id,),
        ).fetchone()
    return dict(updated)


def _ensure_run_notification(
    conn: Any,
    *,
    user_id: str,
    schedule_id: str,
    run_id: str,
    title: str,
    body: str,
    conversation_id: str | None,
    created_at: str,
) -> None:
    conn.execute(
        "INSERT INTO notifications(id,user_id,schedule_id,schedule_run_id,title,body,conversation_id,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (secrets.token_hex(16), user_id, schedule_id, run_id, title, body[:1000], conversation_id, created_at),
    )
    send_push_notification(conn, str(user_id), title)


def _has_pending_approval(events: Any) -> bool:
    if not isinstance(events, list):
        return False
    return any(
        isinstance(event, dict)
        and (event.get("status") == "approval_pending" or bool(event.get("approval")))
        for event in events
    )


def _run_schedule_prompt_inline(schedule: dict[str, Any]) -> dict[str, Any]:
    """Run inside an isolated child process; writes stay on existing approval gates."""
    if config.agent_mode() != "auto":
        raise RuntimeError("AGENT_MODE가 auto가 아니어서 예약 작업을 실행할 수 없습니다.")
    if not config.model_configured():
        raise RuntimeError("모델 제공자가 설정되지 않았습니다.")

    from app.routers import chat as chat_routes
    from app.services.agent_loop import run_agent_loop
    from app.shared import ChatInput

    with get_db() as conn:
        user_row = conn.execute(
            "SELECT id,email,memory_enabled,role FROM users WHERE id=?", (schedule["user_id"],)
        ).fetchone()
    if user_row is None:
        raise RuntimeError("예약 작업 소유자를 찾을 수 없습니다.")
    user = dict(user_row)
    context = chat_routes.prepare_chat(ChatInput(content=str(schedule["prompt"])), user, legacy_search=False)
    events = list(run_agent_loop(
        chat_routes._agent_messages(context),
        chat_routes._agent_context(
            user,
            context["conversation_id"],
            untrusted_seen=context["untrusted_seen"],
            instruction=context["raw_content"],
        ),
        stream=False,
        image_paths=context["image_paths"],
    ))
    result = chat_routes._agent_result(events)
    if result is None:
        raise RuntimeError("에이전트가 결과를 반환하지 않았습니다.")
    sources = chat_routes._merged_sources(context["sources"], result.get("sources", []))
    chat_routes.save_chat_answer(
        context["conversation_id"],
        user,
        str(result.get("answer") or ""),
        sources,
        context["docs"],
        tool_events=result.get("tool_events", []),
        tool_records=result.get("tool_records", []),
        memory_ids=context["memory_ids"],
        user_message=context["raw_content"],
        source_message_id=context["source_message_id"],
    )
    return {
        "conversation_id": context["conversation_id"],
        "answer": str(result.get("answer") or ""),
        "tool_events": result.get("tool_events", []),
    }


def _schedule_worker_entry(schedule: dict[str, Any], result_pipe: Any) -> None:
    try:
        result_pipe.send((True, _run_schedule_prompt_inline(schedule)))
    except BaseException as exc:
        try:
            result_pipe.send((False, str(exc)))
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        result_pipe.close()


def _run_killable_worker(
    schedule_id: str,
    target: Callable[..., None],
    args: tuple[Any, ...],
    *,
    timeout_seconds: int,
    validate: Callable[[], bool] | None = None,
) -> Any:
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    worker = context.Process(
        target=target,
        args=(*args, sender),
        name=f"schedule-worker-{schedule_id[:8]}",
    )
    started = False
    try:
        with _ACTIVE_WORKERS_LOCK:
            current = _ACTIVE_WORKERS.get(schedule_id)
            if current is not None and current.pid is not None and current.is_alive():
                raise RuntimeError("이 예약 작업은 이미 실행 중입니다.")
            _ACTIVE_WORKERS.pop(schedule_id, None)
            if validate is not None and not validate():
                raise RuntimeError("실행 중 예약 작업이 삭제되었습니다.")
            _ACTIVE_WORKERS[schedule_id] = worker
            try:
                worker.start()
                started = True
            except Exception:
                _ACTIVE_WORKERS.pop(schedule_id, None)
                raise
        sender.close()
        timeout = max(1, int(timeout_seconds))
        if not receiver.poll(timeout):
            if worker.is_alive():
                with _ACTIVE_WORKERS_LOCK:
                    _terminate_worker_locked(schedule_id, worker)
                raise TimeoutError("예약 작업이 실행 시간 제한을 초과해 중단되었습니다.")
            raise RuntimeError("예약 작업 worker가 결과를 반환하지 않고 종료되었습니다.")
        succeeded, value = receiver.recv()
        worker.join(timeout=2)
        if worker.is_alive():
            with _ACTIVE_WORKERS_LOCK:
                _terminate_worker_locked(schedule_id, worker)
            raise RuntimeError("예약 작업 worker가 결과 후 종료되지 않았습니다.")
        if not succeeded:
            raise RuntimeError(str(value))
        return value
    except EOFError as exc:
        raise RuntimeError("예약 작업 worker가 결과를 반환하지 않고 종료되었습니다.") from exc
    finally:
        receiver.close()
        sender.close()
        if started:
            with _ACTIVE_WORKERS_LOCK:
                _terminate_worker_locked(schedule_id, worker)


def _execute_schedule_prompt(
    schedule: dict[str, Any],
    cancel_event: threading.Event,
    *,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Run in a killable process so timeout/deletion cannot leave an executor thread alive."""
    del cancel_event  # Process termination is the cancellation mechanism for the real executor.
    schedule_id = str(schedule["id"])
    return _run_killable_worker(
        schedule_id,
        _schedule_worker_entry,
        (schedule,),
        timeout_seconds=max(1, int(timeout_seconds or config.scheduler_run_timeout_seconds())),
        validate=lambda: get_schedule(str(schedule["user_id"]), schedule_id) is not None,
    )


class SchedulerService:
    """Injectable tick scheduler. It claims each due occurrence transactionally."""

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = _utc_now,
        executor: Callable[[dict[str, Any], threading.Event], dict[str, Any]] = _execute_schedule_prompt,
        enabled: Callable[[], bool] = config.scheduler_enabled,
        agent_mode: Callable[[], str] = config.agent_mode,
        missed_policy: Callable[[], str] = config.scheduler_missed_policy,
        tick_seconds: Callable[[], int] = config.scheduler_tick_seconds,
        run_timeout_seconds: Callable[[], int] = config.scheduler_run_timeout_seconds,
        daily_max_runs: Callable[[], int] = config.scheduler_daily_max_runs,
        preflight_enabled: Callable[[], bool] = config.scheduler_preflight_enabled,
        preflight_evaluator: Callable[..., PreflightOutcome] | None = None,
    ) -> None:
        self.clock = clock
        self.executor = executor
        self.enabled = enabled
        self.agent_mode = agent_mode
        self.missed_policy = missed_policy
        self.tick_seconds = tick_seconds
        self.run_timeout_seconds = run_timeout_seconds
        self.daily_max_runs = daily_max_runs
        self.preflight_enabled = preflight_enabled
        self.preflight_evaluator = preflight_evaluator or preflight_service.evaluate
        self._process_lock = threading.Lock()

    def now(self) -> datetime:
        return _aware_utc(self.clock())

    def tick(self, *, startup: bool = False) -> int:
        if not self.enabled():
            return 0
        now = self.now()
        now_text = _timestamp(now)
        with get_db() as conn:
            due_rows = conn.execute(
                f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=? ORDER BY next_run_at,id",
                (now_text,),
            ).fetchall()
        handled = 0
        for row in due_rows:
            schedule = _row_dict(row)
            scheduled_for = _parse_timestamp(str(schedule["next_run_at"]))
            is_missed = startup and scheduled_for < now - timedelta(seconds=max(1, self.tick_seconds()))
            policy = self.missed_policy()
            if is_missed and policy == "skip":
                if self._record_skip(schedule, scheduled_for, now, "missed", "서버 재시작 후 놓친 실행을 건너뛰었습니다."):
                    handled += 1
                continue
            if self.agent_mode() != "auto":
                if self._record_skip(schedule, scheduled_for, now, "agent_off", ""):
                    handled += 1
                continue
            outcome = self._preflight(schedule, now)
            if outcome is not None and outcome.skipped:
                if self._record_skip(
                    schedule,
                    scheduled_for,
                    now,
                    outcome.reason,
                    outcome.message,
                    preflight_state=outcome.state,
                ):
                    handled += 1
                continue
            status = self._run(
                schedule,
                scheduled_for,
                now,
                manual=False,
                preflight_state=outcome.state if outcome is not None else None,
            )
            if status is not None:
                handled += 1
        return handled

    def _preflight(self, schedule: dict[str, Any], now: datetime) -> PreflightOutcome | None:
        """Evaluate the optional lightweight condition without waking the agent."""
        spec = schedule.get("preflight")
        if not spec or not self.preflight_enabled():
            return None
        try:
            outcome = self.preflight_evaluator(spec, schedule.get("preflight_state"), now=now)
        except Exception as exc:  # a broken probe must never stop the scheduled work
            logger.warning("scheduled preflight could not be evaluated: %s", type(exc).__name__)
            return PreflightOutcome(
                decision="run",
                reason="preflight_error",
                warnings=(type(exc).__name__,),
            )
        if not isinstance(outcome, PreflightOutcome):
            return PreflightOutcome(decision="run", reason="preflight_error", warnings=("invalid_outcome",))
        return outcome

    def run_now(self, user_id: str, schedule_id: str, request_id: str | None = None) -> dict[str, Any]:
        if not self.enabled():
            raise HTTPException(status_code=503, detail="예약 실행이 서버 설정에서 꺼져 있습니다.")
        with get_db() as conn:
            row = conn.execute(
                f"SELECT {_SCHEDULE_COLUMNS} FROM schedules WHERE id=? AND user_id=?",
                (schedule_id, user_id),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="예약 작업을 찾을 수 없습니다.")
        schedule = _row_dict(row)
        now = self.now()
        # Manual runs bypass the preflight on purpose: the user asked for this run now.
        run_id = self._run(schedule, now, now, manual=True, manual_request_id=request_id)
        with get_db() as conn:
            result = conn.execute(
                "SELECT id,status,conversation_id,error,scheduled_for,started_at,finished_at FROM schedule_runs WHERE id=?",
                (run_id,),
            ).fetchone() if run_id else None
        return dict(result) if result else {"status": "skipped"}

    def _daily_count(self, conn: Any, user_id: str, now: datetime) -> int:
        row = conn.execute(
            "SELECT run_count FROM schedule_daily_usage WHERE user_id=? AND utc_day=?",
            (user_id, now.date().isoformat()),
        ).fetchone()
        return int(row["run_count"]) if row else 0

    def _record_skip(
        self,
        schedule: dict[str, Any],
        scheduled_for: datetime,
        now: datetime,
        reason: str,
        message: str,
        *,
        manual: bool = False,
        manual_request_id: str | None = None,
        preflight_state: dict[str, Any] | None = None,
    ) -> bool:
        run_id = secrets.token_hex(16)
        scheduled_text = _timestamp(scheduled_for)
        now_text = _timestamp(now)
        with self._process_lock, get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT id,cron_expr,run_at,timezone,next_run_at FROM schedules WHERE id=? AND user_id=?",
                (schedule["id"], schedule["user_id"]),
            ).fetchone()
            if current is None:
                return False
            if manual and manual_request_id:
                existing = conn.execute(
                    "SELECT id FROM schedule_runs WHERE schedule_id=? AND manual_request_id=?",
                    (schedule["id"], manual_request_id),
                ).fetchone()
                if existing:
                    return False
            if manual and conn.execute(
                "SELECT id FROM schedule_runs WHERE schedule_id=? AND status='running' LIMIT 1",
                (schedule["id"],),
            ).fetchone():
                return False
            if not manual and current["next_run_at"] != scheduled_text:
                return False
            try:
                conn.execute(
                    "INSERT INTO schedule_runs(id,schedule_id,status,error,scheduled_for,finished_at,manual_request_id) VALUES(?,?,?,?,?,?,?)",
                    (run_id, schedule["id"], "skipped", message or None, scheduled_text, now_text, manual_request_id if manual else None),
                )
            except Exception as exc:
                if "UNIQUE constraint failed" in str(exc):
                    return False
                raise
            next_at = current["next_run_at"] if manual else (_next_run_at(dict(current), now) if current["cron_expr"] else None)
            if preflight_state is not None:
                conn.execute(
                    "UPDATE schedules SET last_run_at=?,next_run_at=?,"
                    "enabled=CASE WHEN cron_expr IS NULL AND ?=1 THEN 0 ELSE enabled END,updated_at=?,"
                    "preflight_state_json=?,last_preflight_at=? WHERE id=? AND user_id=?",
                    (
                        now_text, next_at, int(not manual), now_text,
                        json.dumps(preflight_state, ensure_ascii=False), now_text,
                        schedule["id"], schedule["user_id"],
                    ),
                )
            else:
                conn.execute(
                    "UPDATE schedules SET last_run_at=?,next_run_at=?,"
                    "enabled=CASE WHEN cron_expr IS NULL AND ?=1 THEN 0 ELSE enabled END,updated_at=? WHERE id=? AND user_id=?",
                    (now_text, next_at, int(not manual), now_text, schedule["id"], schedule["user_id"]),
                )
            if reason == "agent_off":
                audit(conn, str(schedule["user_id"]), "scheduler.skipped_agent_off", {"schedule_id": schedule["id"], "run_id": run_id})
            elif reason == "missed":
                audit(conn, str(schedule["user_id"]), "scheduler.missed_skipped", {"schedule_id": schedule["id"], "run_id": run_id})
            elif reason in {"preflight_unchanged", "preflight_status", "preflight_condition"}:
                audit(conn, str(schedule["user_id"]), "scheduler.preflight_skipped", {
                    "schedule_id": schedule["id"],
                    "run_id": run_id,
                    "preflight_reason": reason,
                })
            elif reason == "daily_cap":
                audit(conn, str(schedule["user_id"]), "scheduler.daily_cap", {"schedule_id": schedule["id"], "run_id": run_id})
                _ensure_run_notification(
                    conn,
                    user_id=str(schedule["user_id"]),
                    schedule_id=str(schedule["id"]),
                    run_id=run_id,
                    title="예약 실행 한도 도달",
                    body="오늘의 예약 실행 상한에 도달해 이 실행을 건너뛰었습니다.",
                    conversation_id=None,
                    created_at=now_text,
                )
        return True

    def _run(
        self,
        schedule: dict[str, Any],
        scheduled_for: datetime,
        now: datetime,
        *,
        manual: bool,
        manual_request_id: str | None = None,
        preflight_state: dict[str, Any] | None = None,
    ) -> str | None:
        if not self.enabled():
            return None
        if self.agent_mode() != "auto":
            self._record_skip(
                schedule,
                scheduled_for,
                now,
                "agent_off",
                "",
                manual=manual,
                manual_request_id=manual_request_id,
            )
            with get_db() as conn:
                row = None
                if manual and manual_request_id:
                    row = conn.execute(
                        "SELECT id FROM schedule_runs WHERE schedule_id=? AND manual_request_id=?",
                        (schedule["id"], manual_request_id),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT id FROM schedule_runs WHERE schedule_id=? AND scheduled_for=?",
                        (schedule["id"], _timestamp(scheduled_for)),
                    ).fetchone()
                if row is None and manual:
                    row = conn.execute(
                        "SELECT id FROM schedule_runs WHERE schedule_id=? AND status='running' ORDER BY started_at LIMIT 1",
                        (schedule["id"],),
                    ).fetchone()
            return str(row["id"]) if row else None
        run_id = secrets.token_hex(16)
        now_text = _timestamp(now)
        scheduled_text = _timestamp(scheduled_for)
        with self._process_lock, get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT id,cron_expr,run_at,timezone,next_run_at,enabled FROM schedules WHERE id=? AND user_id=?",
                (schedule["id"], schedule["user_id"]),
            ).fetchone()
            if current is None or (not manual and not current["enabled"]):
                return None
            if manual and manual_request_id:
                existing = conn.execute(
                    "SELECT id FROM schedule_runs WHERE schedule_id=? AND manual_request_id=?",
                    (schedule["id"], manual_request_id),
                ).fetchone()
                if existing:
                    return str(existing["id"])
            active_run = conn.execute(
                "SELECT id FROM schedule_runs WHERE schedule_id=? AND status='running' ORDER BY started_at LIMIT 1",
                (schedule["id"],),
            ).fetchone()
            if active_run:
                return str(active_run["id"]) if manual else None
            if not manual and current["next_run_at"] != scheduled_text:
                return None
            if self._daily_count(conn, str(schedule["user_id"]), now) >= self.daily_max_runs():
                # Record the cap outcome transactionally without claiming an execution.
                conn.execute(
                    "INSERT INTO schedule_runs(id,schedule_id,status,error,scheduled_for,finished_at,manual_request_id) VALUES(?,?,?,?,?,?,?)",
                    (run_id, schedule["id"], "skipped", "일일 실행 상한에 도달했습니다.", scheduled_text, now_text, manual_request_id if manual else None),
                )
                next_at = current["next_run_at"] if manual else (_next_run_at(dict(current), now) if current["cron_expr"] else None)
                conn.execute(
                    "UPDATE schedules SET last_run_at=?,next_run_at=?,enabled=CASE WHEN cron_expr IS NULL AND ?=1 THEN 0 ELSE enabled END,updated_at=? WHERE id=?",
                    (now_text, next_at, int(not manual), now_text, schedule["id"]),
                )
                audit(conn, str(schedule["user_id"]), "scheduler.daily_cap", {"schedule_id": schedule["id"], "run_id": run_id})
                _ensure_run_notification(
                    conn,
                    user_id=str(schedule["user_id"]), schedule_id=str(schedule["id"]), run_id=run_id,
                    title="예약 실행 한도 도달", body="오늘의 예약 실행 상한에 도달해 이 실행을 건너뛰었습니다.",
                    conversation_id=None, created_at=now_text,
                )
                return run_id
            conn.execute(
                "INSERT INTO schedule_runs(id,schedule_id,status,scheduled_for,started_at,manual_request_id) VALUES(?,?,?,?,?,?)",
                (run_id, schedule["id"], "running", scheduled_text, now_text, manual_request_id if manual else None),
            )
            conn.execute(
                "INSERT INTO schedule_daily_usage(user_id,utc_day,run_count) VALUES(?,?,1) "
                "ON CONFLICT(user_id,utc_day) DO UPDATE SET run_count=run_count+1",
                (str(schedule["user_id"]), now.date().isoformat()),
            )
            if not manual:
                next_at = _next_run_at(dict(current), now) if current["cron_expr"] else None
                if preflight_state is not None:
                    conn.execute(
                        "UPDATE schedules SET last_run_at=?,next_run_at=?,"
                        "enabled=CASE WHEN cron_expr IS NULL THEN 0 ELSE enabled END,updated_at=?,"
                        "preflight_state_json=?,last_preflight_at=? WHERE id=?",
                        (
                            now_text, next_at, now_text,
                            json.dumps(preflight_state, ensure_ascii=False), now_text, schedule["id"],
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE schedules SET last_run_at=?,next_run_at=?,"
                        "enabled=CASE WHEN cron_expr IS NULL THEN 0 ELSE enabled END,updated_at=? WHERE id=?",
                        (now_text, next_at, now_text, schedule["id"]),
                    )
            else:
                conn.execute("UPDATE schedules SET last_run_at=?,updated_at=? WHERE id=?", (now_text, now_text, schedule["id"]))
            audit(conn, str(schedule["user_id"]), "scheduler.run_started", {"schedule_id": schedule["id"], "run_id": run_id, "manual": manual})

        if self.executor is _execute_schedule_prompt:
            try:
                result = _execute_schedule_prompt(
                    schedule,
                    threading.Event(),
                    timeout_seconds=max(1, self.run_timeout_seconds()),
                )
            except Exception as exc:
                self._finish_run(run_id, schedule, status="failed", now=self.now(), error=str(exc), result=None)
            else:
                self._finish_run(run_id, schedule, status="completed", now=self.now(), error=None, result=result or {})
            return run_id

        cancel_event = threading.Event()
        outcome: queue.Queue[tuple[dict[str, Any] | None, Exception | None]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                outcome.put((self.executor(schedule, cancel_event), None))
            except Exception as exc:  # executor boundary: status and notification are persisted below
                outcome.put((None, exc))

        worker = threading.Thread(target=invoke, name=f"schedule-run-{run_id[:8]}", daemon=True)
        worker.start()
        worker.join(timeout=max(1, self.run_timeout_seconds()))
        if worker.is_alive():
            cancel_event.set()
            self._finish_run(run_id, schedule, status="failed", now=self.now(), error="예약 작업이 실행 시간 제한을 초과했습니다.", result=None)
            return run_id
        result, error = outcome.get_nowait()
        if error is not None:
            self._finish_run(run_id, schedule, status="failed", now=self.now(), error=str(error), result=None)
        else:
            self._finish_run(run_id, schedule, status="completed", now=self.now(), error=None, result=result or {})
        return run_id

    def _finish_run(
        self,
        run_id: str,
        schedule: dict[str, Any],
        *,
        status: str,
        now: datetime,
        error: str | None,
        result: dict[str, Any] | None,
    ) -> None:
        now_text = _timestamp(now)
        result = result or {}
        conversation_id = result.get("conversation_id")
        answer = str(result.get("answer") or "").strip()
        pending_approval = _has_pending_approval(result.get("tool_events"))
        if status == "completed":
            title = "예약 작업 완료"
            body = f"{schedule['name']} 실행이 끝났습니다. "
            body += "확인이 필요한 작업은 승인 대기 중입니다." if pending_approval else (answer[:800] or "새 대화에서 실행 결과를 확인할 수 있습니다.")
        else:
            title = "예약 작업 실패"
            body = (error or "예약 작업을 완료하지 못했습니다.")[:800]
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE schedule_runs SET status=?,conversation_id=?,error=?,finished_at=? WHERE id=? AND status='running'",
                (status, conversation_id, (error or "")[:1000] or None, now_text, run_id),
            ).rowcount
            if not changed:
                return
            _ensure_run_notification(
                conn,
                user_id=str(schedule["user_id"]), schedule_id=str(schedule["id"]), run_id=run_id,
                title=title, body=body, conversation_id=conversation_id, created_at=now_text,
            )
            audit(conn, str(schedule["user_id"]), f"scheduler.run_{status}", {"schedule_id": schedule["id"], "run_id": run_id, "conversation_id": conversation_id})
        if status == "failed":
            logger.warning("scheduled run failed: schedule_id=%s run_id=%s", schedule["id"], run_id)


_scheduler_lock = threading.Lock()
_scheduler_service: SchedulerService | None = None
_scheduler_thread: threading.Thread | None = None
_scheduler_stop: threading.Event | None = None


def _scheduler_loop(service: SchedulerService, stop_event: threading.Event) -> None:
    service.tick(startup=True)
    while not stop_event.wait(max(1, service.tick_seconds())):
        try:
            service.tick()
        except Exception:
            logger.exception("scheduler tick failed")


def start_scheduler() -> bool:
    global _scheduler_service, _scheduler_thread, _scheduler_stop
    if not config.scheduler_enabled():
        return False
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return True
        service = SchedulerService()
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_scheduler_loop,
            args=(service, stop_event),
            name="morrow-scheduler",
            daemon=True,
        )
        _scheduler_service = service
        _scheduler_stop = stop_event
        _scheduler_thread = thread
        thread.start()
    return True


def stop_scheduler() -> None:
    global _scheduler_service, _scheduler_thread, _scheduler_stop
    with _scheduler_lock:
        stop_event = _scheduler_stop
        thread = _scheduler_thread
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5.0)
    with _scheduler_lock:
        if _scheduler_thread is thread and (thread is None or not thread.is_alive()):
            _scheduler_service = None
            _scheduler_thread = None
            _scheduler_stop = None
