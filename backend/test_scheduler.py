from datetime import datetime, timezone

from app import config
from app.database import get_db, init_db
from app.services.scheduler import execute_schedule, next_occurrence


def _user():
    return ("u1", "scheduler@example.test", "hash", "2026-12-08T00:00:00+00:00")


def test_cron_next_occurrence_uses_seoul_timezone():
    now = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)
    result = next_occurrence("0 8 * * *", None, "Asia/Seoul", now)
    assert result.isoformat() == "2026-12-08T23:00:00+00:00"


def test_execute_schedule_claims_once_and_creates_notification(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "scheduler.sqlite3")
    init_db()
    with get_db() as conn:
        conn.execute("INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)", _user())
        conn.execute("INSERT INTO schedules(id,user_id,name,prompt,cron_expr,timezone,enabled,next_run_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", ("s1", "u1", "합성 알림", "오늘 요약", "* * * * *", "Asia/Seoul", 1, "2026-12-08T00:00:00+00:00", "2026-12-07T00:00:00+00:00", "2026-12-07T00:00:00+00:00"))
    calls = []
    def fake_executor(user_id, prompt, conversation_id):
        calls.append((user_id, prompt, conversation_id))
        return "합성 실행 결과"
    now = datetime(2026, 12, 8, 0, 1, tzinfo=timezone.utc)
    result = execute_schedule("s1", now=now, executor=fake_executor)
    assert result["status"] == "completed"
    assert len(calls) == 1
    assert execute_schedule("s1", now=now, executor=fake_executor)["status"] == "skipped"
    with get_db() as conn:
        notification = conn.execute("SELECT body FROM notifications WHERE user_id='u1'").fetchone()
        run = conn.execute("SELECT status FROM schedule_runs WHERE schedule_id='s1'").fetchone()
    assert notification["body"] == "합성 실행 결과"
    assert run["status"] == "completed"
