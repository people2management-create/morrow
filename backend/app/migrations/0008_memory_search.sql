-- unicode61 prefix queries scored 10/10 on a 30-memory / 10-query Korean mini-golden set;
-- trigram substring queries scored 8/10 and could not match two-character Korean terms.
ALTER TABLE memories ADD COLUMN kind TEXT NOT NULL DEFAULT 'fact'
    CHECK(kind IN ('fact','preference','task'));
ALTER TABLE memories ADD COLUMN status TEXT NOT NULL DEFAULT 'active'
    CHECK(status IN ('active','proposed','archived'));
ALTER TABLE memories ADD COLUMN source_message_id TEXT;
ALTER TABLE memories ADD COLUMN last_used_at TEXT;
ALTER TABLE memories ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0;

CREATE INDEX idx_memories_user_status ON memories(user_id, status);

CREATE VIRTUAL TABLE memories_fts USING fts5(
    memory_id UNINDEXED,
    content,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER memories_fts_insert AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(memory_id, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER memories_fts_delete AFTER DELETE ON memories BEGIN
    DELETE FROM memories_fts WHERE memory_id = old.id;
END;
CREATE TRIGGER memories_fts_update AFTER UPDATE OF content ON memories BEGIN
    DELETE FROM memories_fts WHERE memory_id = old.id;
    INSERT INTO memories_fts(memory_id, content) VALUES (new.id, new.content);
END;

INSERT INTO memories_fts(memory_id, content)
SELECT id, content FROM memories;
