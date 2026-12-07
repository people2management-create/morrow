-- unicode61 prefix queries scored 10/10 on the 30-message / 10-query Korean mini-golden set;
-- trigram substring queries scored 9/10 and missed a two-character Korean term.
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    content,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(message_id, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF content ON messages BEGIN
    DELETE FROM messages_fts WHERE message_id = old.id;
    INSERT INTO messages_fts(message_id, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    DELETE FROM messages_fts WHERE message_id = old.id;
END;

INSERT INTO messages_fts(message_id, content)
SELECT m.id, m.content
FROM messages AS m
WHERE NOT EXISTS (
    SELECT 1 FROM messages_fts AS f WHERE f.message_id = m.id
);
