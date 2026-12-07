ALTER TABLE approvals ADD COLUMN tool_call_id TEXT;
ALTER TABLE approvals ADD COLUMN conversation_id TEXT;
ALTER TABLE approvals ADD COLUMN expires_at TEXT;
ALTER TABLE approvals ADD COLUMN influenced_by_untrusted INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_approvals_user_status_expiry
    ON approvals(user_id, status, expires_at);
