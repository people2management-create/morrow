-- P0-6: browser automation (server-side sessions) + encrypted secret vault.
-- Secrets live encrypted; only metadata columns are ever selected for API/tool replies.

CREATE TABLE IF NOT EXISTS vault_logins (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    site TEXT NOT NULL,
    username TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    password_encrypted TEXT NOT NULL,
    totp_secret_encrypted TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vault_logins_user_site ON vault_logins(user_id, site, username);
CREATE INDEX IF NOT EXISTS idx_vault_logins_user ON vault_logins(user_id, updated_at);

CREATE TABLE IF NOT EXISTS vault_cards (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    last4 TEXT NOT NULL,
    expiry_month INTEGER NOT NULL CHECK(expiry_month BETWEEN 1 AND 12),
    expiry_year INTEGER NOT NULL CHECK(expiry_year BETWEEN 2000 AND 2100),
    cardholder TEXT NOT NULL DEFAULT '',
    card_encrypted TEXT NOT NULL,
    cvc_encrypted TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vault_cards_user ON vault_cards(user_id, updated_at);

-- Browser sessions are owned by one user and are intentionally metadata-only:
-- page text never lands in this table. A session that needs the user's decision
-- moves to 'handover' until a browser.handover approval is granted.
CREATE TABLE IF NOT EXISTS browser_sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'handover', 'closed', 'expired')),
    driver TEXT NOT NULL DEFAULT '',
    current_url TEXT NOT NULL DEFAULT '',
    page_title TEXT NOT NULL DEFAULT '',
    handover_reason TEXT,
    handover_approval_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_browser_sessions_user ON browser_sessions(user_id, status, last_used_at);
