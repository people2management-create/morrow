-- #5 Topic & episode memory: single-line facts keep their existing table and
-- search; topics accumulate and merge facts around a subject, episodes keep a
-- time axis (start/end) for a conversation or work segment. Both are separate
-- stores so memory search, proposals and injection keep working unchanged.
CREATE TABLE IF NOT EXISTS memory_topics (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
    source TEXT NOT NULL DEFAULT '사용자 직접 추가',
    fact_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, key)
);

CREATE TABLE IF NOT EXISTS memory_topic_facts (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES memory_topics(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    key TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '사용자 직접 추가',
    memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(topic_id, key)
);

CREATE TABLE IF NOT EXISTS memory_episodes (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    topic_id TEXT REFERENCES memory_topics(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    tldr TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'AI 자동 정리',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Native topic linkage for a single-line memory; NULL keeps the old behaviour.
ALTER TABLE memories ADD COLUMN topic_id TEXT REFERENCES memory_topics(id) ON DELETE SET NULL;
-- The model's proposed subject name is kept only as a hint: a topic is created
-- when the user accepts the memory, not when the proposal is generated.
ALTER TABLE memories ADD COLUMN topic_hint TEXT;

CREATE INDEX IF NOT EXISTS idx_memory_topics_user_status
    ON memory_topics(user_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_topic_facts_topic
    ON memory_topic_facts(topic_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_episodes_user_time
    ON memory_episodes(user_id, started_at);
CREATE INDEX IF NOT EXISTS idx_memory_episodes_conversation
    ON memory_episodes(conversation_id, ended_at);
CREATE INDEX IF NOT EXISTS idx_memories_topic ON memories(topic_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_topics_fts USING fts5(
    topic_id UNINDEXED,
    name,
    summary,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_episodes_fts USING fts5(
    episode_id UNINDEXED,
    title,
    tldr,
    body,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS memory_topics_fts_insert AFTER INSERT ON memory_topics BEGIN
    INSERT INTO memory_topics_fts(topic_id, name, summary) VALUES (new.id, new.name, new.summary);
END;
CREATE TRIGGER IF NOT EXISTS memory_topics_fts_delete AFTER DELETE ON memory_topics BEGIN
    DELETE FROM memory_topics_fts WHERE topic_id = old.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_topics_fts_update AFTER UPDATE OF name, summary ON memory_topics BEGIN
    DELETE FROM memory_topics_fts WHERE topic_id = old.id;
    INSERT INTO memory_topics_fts(topic_id, name, summary) VALUES (new.id, new.name, new.summary);
END;

CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_insert AFTER INSERT ON memory_episodes BEGIN
    INSERT INTO memory_episodes_fts(episode_id, title, tldr, body)
    VALUES (new.id, new.title, new.tldr, new.body);
END;
CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_delete AFTER DELETE ON memory_episodes BEGIN
    DELETE FROM memory_episodes_fts WHERE episode_id = old.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_update AFTER UPDATE OF title, tldr, body ON memory_episodes BEGIN
    DELETE FROM memory_episodes_fts WHERE episode_id = old.id;
    INSERT INTO memory_episodes_fts(episode_id, title, tldr, body)
    VALUES (new.id, new.title, new.tldr, new.body);
END;

INSERT INTO memory_topics_fts(topic_id, name, summary)
SELECT id, name, summary FROM memory_topics;
INSERT INTO memory_episodes_fts(episode_id, title, tldr, body)
SELECT id, title, tldr, body FROM memory_episodes;
