ALTER TABLE messages ADD COLUMN memory_ids_json TEXT NOT NULL DEFAULT '[]';

-- A retried answer job must not create the same automatic proposal twice.
CREATE UNIQUE INDEX idx_memories_auto_proposal_source_content
    ON memories(user_id, source_message_id, content)
    WHERE source_message_id IS NOT NULL AND source='AI 자동 제안';
