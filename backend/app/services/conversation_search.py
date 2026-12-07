from __future__ import annotations

import re
import sqlite3
from typing import Any

from app import config
from app.database import get_db

_FTS_TOKEN = re.compile(r"[\w]+", re.UNICODE)


def _query_terms(query: str) -> list[str]:
    return list(dict.fromkeys(term for term in _FTS_TOKEN.findall(query.casefold()) if term))[:64]


def _fts_query(query: str) -> str:
    """Build a quoted unicode61 prefix query; user input never becomes FTS syntax."""
    terms = _query_terms(query)
    return " OR ".join(
        f'"{term.replace(chr(34), chr(34) * 2)}"' + ("*" if len(term) >= 2 else "")
        for term in terms
    )


def _snippet(content: str, terms: list[str], max_chars: int | None = None) -> str:
    """Return a plain-text excerpt near the first query token, bounded by characters."""
    width = max_chars if max_chars is not None else config.conversation_search_snippet_chars()
    if len(content) <= width:
        return content
    folded = content.casefold()
    positions = [folded.find(term.casefold()) for term in terms]
    positions = [position for position in positions if position >= 0]
    match_at = min(positions) if positions else 0
    start = max(0, match_at - width // 2)
    end = min(len(content), start + width)
    if end == len(content):
        start = max(0, end - width)
    excerpt = content[start:end]
    if start:
        excerpt = "…" + excerpt[1:]
    if end < len(content):
        excerpt = excerpt[:-1] + "…"
    return excerpt


def search_conversations(
    user_id: str,
    query: str,
    limit: int | None = None,
    exclude_conversation_id: str | None = None,
) -> list[dict[str, Any]]:
    """Search the user's messages, returning the best matching message per conversation."""
    cleaned = query.strip()
    terms = _query_terms(cleaned)
    match = _fts_query(cleaned)
    if len(cleaned) < 2 or not match or not terms:
        return []
    result_limit = min(
        config.conversation_search_max_limit(),
        max(1, int(limit if limit is not None else config.conversation_search_default_limit())),
    )
    exclude_clause = " AND c.id != ?" if exclude_conversation_id else ""
    params: list[Any] = [match, user_id]
    if exclude_conversation_id:
        params.append(exclude_conversation_id)
    params.append(result_limit)
    with get_db() as conn:
        rows = conn.execute(
            "WITH matched AS MATERIALIZED ("
            "  SELECT c.id AS conversation_id,c.title,m.id AS message_id,m.role,m.content,m.created_at,"
            "         bm25(messages_fts) AS rank "
            "  FROM messages_fts "
            "  JOIN messages AS m ON m.id=messages_fts.message_id "
            "  JOIN conversations AS c ON c.id=m.conversation_id "
            "  WHERE messages_fts MATCH ? AND c.user_id=?"
            + exclude_clause
            + "), ranked AS ("
            "  SELECT *,ROW_NUMBER() OVER (PARTITION BY conversation_id ORDER BY rank,created_at DESC,message_id) AS hit_order "
            "  FROM matched"
            ") SELECT conversation_id,title,message_id,role,content,created_at,rank "
            "FROM ranked WHERE hit_order=1 ORDER BY rank,created_at DESC,conversation_id LIMIT ?",
            params,
        ).fetchall()
    return [
        {
            "conversation_id": str(row["conversation_id"]),
            "title": str(row["title"]),
            "message_id": str(row["message_id"]),
            "role": str(row["role"]),
            "snippet": _snippet(str(row["content"]), terms),
            "created_at": str(row["created_at"]),
            "score": round(-float(row["rank"]), 8),
        }
        for row in rows
    ]
