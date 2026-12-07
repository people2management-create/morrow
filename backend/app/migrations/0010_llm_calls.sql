CREATE TABLE IF NOT EXISTS llm_calls (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    conversation_id TEXT,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    ttft_ms INTEGER,
    total_ms INTEGER,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_created_at ON llm_calls(created_at);
CREATE INDEX IF NOT EXISTS idx_llm_calls_user_created ON llm_calls(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_llm_calls_purpose_created ON llm_calls(purpose, created_at);
