CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL,
    cron_expr TEXT,
    run_at TEXT,
    timezone TEXT NOT NULL DEFAULT 'Asia/Seoul',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    last_run_at TEXT,
    next_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((cron_expr IS NOT NULL AND run_at IS NULL) OR (cron_expr IS NULL AND run_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS schedule_runs (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed', 'skipped')),
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    error TEXT,
    scheduled_for TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    manual_request_id TEXT,
    UNIQUE(schedule_id, scheduled_for)
);

CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    schedule_id TEXT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    schedule_run_id TEXT REFERENCES schedule_runs(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    read_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at);
CREATE INDEX IF NOT EXISTS idx_schedules_user_created ON schedules(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule_started ON schedule_runs(schedule_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_schedule_runs_started ON schedule_runs(started_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_schedule_runs_manual_request ON schedule_runs(schedule_id, manual_request_id) WHERE manual_request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_notifications_user_created ON notifications(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_schedule ON notifications(schedule_id, created_at DESC);

-- Retain the per-user daily run cap even when a schedule and its history are deleted.
CREATE TABLE IF NOT EXISTS schedule_daily_usage (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    utc_day TEXT NOT NULL,
    run_count INTEGER NOT NULL DEFAULT 0 CHECK(run_count >= 0),
    PRIMARY KEY(user_id, utc_day)
);
