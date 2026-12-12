CREATE TABLE live_voice_sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    room_name TEXT NOT NULL UNIQUE,
    participant_identity TEXT NOT NULL UNIQUE,
    dispatch_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('starting', 'active', 'closed')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE UNIQUE INDEX idx_live_voice_one_active_user
    ON live_voice_sessions(user_id)
    WHERE status IN ('starting', 'active');
CREATE INDEX idx_live_voice_expiry
    ON live_voice_sessions(expires_at, status);
