-- PCI follow-up to 0023: the vault stores card *metadata* only.
--
-- A full card number (PAN) and the CVC never belong in this app: a stored CVC may not
-- be kept after authorization (PCI DSS 3.2), and keeping the PAN turns the database
-- into cardholder-data storage. The two ciphertext columns are dropped and every
-- existing row keeps its label/brand/last4/expiry/cardholder metadata, so a user's
-- saved cards stay listed and deletable. Dropping the table removes the ciphertext from the
-- live schema; SQLite does not zero freed pages, and the automatic pre-migration copy
-- (kept per PREMIGRATION_BACKUP_KEEP) still holds the old rows until it is pruned.
--
-- SQLite cannot drop NOT NULL columns in place, so the table is rebuilt:
-- create -> copy metadata -> drop the old table -> rename, then recreate the index.

CREATE TABLE IF NOT EXISTS vault_cards_metadata (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    last4 TEXT NOT NULL,
    expiry_month INTEGER NOT NULL CHECK(expiry_month BETWEEN 1 AND 12),
    expiry_year INTEGER NOT NULL CHECK(expiry_year BETWEEN 2000 AND 2100),
    cardholder TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

INSERT INTO vault_cards_metadata(
    id, user_id, label, brand, last4, expiry_month, expiry_year, cardholder, created_at, updated_at
)
SELECT id, user_id, label, brand, last4, expiry_month, expiry_year, cardholder, created_at, updated_at
FROM vault_cards;

-- The old table (and with it card_encrypted / cvc_encrypted) is dropped, not archived:
-- the point of this migration is that the ciphertext no longer exists on disk.
DROP TABLE vault_cards;

ALTER TABLE vault_cards_metadata RENAME TO vault_cards;

CREATE INDEX IF NOT EXISTS idx_vault_cards_user ON vault_cards(user_id, updated_at);
