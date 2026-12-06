CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    message_id TEXT REFERENCES messages(id) ON DELETE SET NULL,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    result_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
    event_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_user_created ON tool_calls(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_calls_message ON tool_calls(message_id, created_at);
