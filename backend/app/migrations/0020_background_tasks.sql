-- #3 Async background task delegation: a durable task row plus an append-only
-- progress/steer log. The agent loop is unchanged for normal turns; a background
-- segment reuses it with a steer/stop hook so a running task can be redirected.
CREATE TABLE IF NOT EXISTS background_tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'running', 'waiting', 'completed', 'failed', 'canceled')),
    waiting_reason TEXT,
    messages_json TEXT NOT NULL DEFAULT '[]',
    result_text TEXT,
    error TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    steered_count INTEGER NOT NULL DEFAULT 0,
    last_steer_seq INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS background_task_events (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES background_tasks(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL
        CHECK(kind IN ('queued', 'started', 'progress', 'steer', 'steer_applied',
                       'waiting', 'completed', 'failed', 'canceled', 'note')),
    message TEXT NOT NULL DEFAULT '',
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(task_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_background_tasks_user_created
    ON background_tasks(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_background_tasks_active
    ON background_tasks(user_id, status);
CREATE INDEX IF NOT EXISTS idx_background_task_events_task
    ON background_task_events(task_id, seq);
