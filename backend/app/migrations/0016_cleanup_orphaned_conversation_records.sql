DELETE FROM tool_calls
WHERE conversation_id IS NULL
   OR NOT EXISTS (
       SELECT 1
       FROM conversations AS c
       WHERE c.id = tool_calls.conversation_id
         AND c.user_id = tool_calls.user_id
   );

DELETE FROM approvals
WHERE conversation_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM conversations AS c
      WHERE c.id = approvals.conversation_id
        AND c.user_id = approvals.user_id
  )
  AND status IN ('pending', 'expired', 'rejected', 'failed');

UPDATE approvals
SET conversation_id = NULL
WHERE conversation_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM conversations AS c
      WHERE c.id = approvals.conversation_id
        AND c.user_id = approvals.user_id
  )
  AND status NOT IN ('pending', 'expired', 'rejected', 'failed');
