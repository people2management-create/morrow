ALTER TABLE documents ADD COLUMN index_status TEXT NOT NULL DEFAULT 'pending'
    CHECK(index_status IN ('pending','ready','failed'));
ALTER TABLE documents ADD COLUMN indexed_at TEXT;

CREATE TABLE document_chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ord INTEGER NOT NULL,
    page INTEGER,
    text TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(document_id, ord)
);
CREATE INDEX idx_document_chunks_owner ON document_chunks(user_id, document_id, ord);

CREATE VIRTUAL TABLE chunks_fts USING fts5(
    chunk_id UNINDEXED,
    text,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER document_chunks_fts_insert AFTER INSERT ON document_chunks BEGIN
    INSERT INTO chunks_fts(chunk_id, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER document_chunks_fts_delete AFTER DELETE ON document_chunks BEGIN
    DELETE FROM chunks_fts WHERE chunk_id = old.id;
END;
CREATE TRIGGER document_chunks_fts_update AFTER UPDATE OF text ON document_chunks BEGIN
    DELETE FROM chunks_fts WHERE chunk_id = old.id;
    INSERT INTO chunks_fts(chunk_id, text) VALUES (new.id, new.text);
END;
