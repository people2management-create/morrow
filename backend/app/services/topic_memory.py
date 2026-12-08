"""Topic & episode memory (#5).

Single-line facts keep living in ``memories``. This module adds the two shapes
that a flat fact list cannot express:

* ``memory_topics`` — one subject (a project, a trip, a person) that accumulates
  and merges facts, with a rolling summary. Topic names are matched on a
  normalized key so "싱가포르 여행" and "싱가포르여행" are the same topic.
* ``memory_episodes`` — a conversation or work segment on a real time axis
  (``started_at``/``ended_at``) with a title, TLDR and body, searched by keyword
  and by an overlapping time range.

Both stores are separate from ``memories`` so existing search, proposal and
injection behaviour is unchanged when no topic or episode exists.
"""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from app import config
from app.database import get_db
from app.services.memory_search import _fts_query as build_fts_query
from app.shared import iso_now

logger = logging.getLogger("morrow.memory.topics")

MAX_TOPIC_NAME_CHARS = 60
MAX_SUMMARY_CHARS = 4000
MAX_FACT_CHARS = 1000
MAX_FACTS_PER_TOPIC = 300
MAX_EPISODE_TITLE_CHARS = 160
MAX_EPISODE_TLDR_CHARS = 2000

_TOPIC_FIELDS = (
    "id", "user_id", "name", "summary", "status", "source", "fact_count",
    "created_at", "updated_at",
)
_EPISODE_FIELDS = (
    "id", "user_id", "conversation_id", "topic_id", "title", "tldr", "body",
    "started_at", "ended_at", "message_count", "source", "created_at", "updated_at",
)
_TOPIC_COLUMNS = ",".join(_TOPIC_FIELDS)
_EPISODE_COLUMNS = ",".join(_EPISODE_FIELDS)


# --- normalization & time ----------------------------------------------------

def normalize_topic_key(name: str) -> str:
    """Whitespace-insensitive key so "싱가포르 여행" and "싱가포르여행" merge."""
    normalized = unicodedata.normalize("NFKC", str(name)).casefold()
    return re.sub(r"\s+", "", normalized).strip()


def _fact_key(content: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(content)).casefold()
    return re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE)


def _clean_name(name: str, *, label: str = "주제 이름") -> str:
    cleaned = " ".join(str(name).split())
    if not cleaned:
        raise HTTPException(status_code=422, detail=f"{label}이 비어 있습니다.")
    if len(cleaned) > MAX_TOPIC_NAME_CHARS:
        raise HTTPException(status_code=422, detail=f"{label}은 {MAX_TOPIC_NAME_CHARS}자 이하여야 합니다.")
    if not _fact_key(cleaned):
        raise HTTPException(status_code=422, detail=f"{label}에 글자가 필요합니다.")
    return cleaned


def _clean_multiline(value: str, *, limit: int, label: str) -> str:
    cleaned = str(value).strip()
    if len(cleaned) > limit:
        raise HTTPException(status_code=422, detail=f"{label}은 {limit}자 이하여야 합니다.")
    return cleaned


def parse_timestamp(value: Any, *, label: str = "시각") -> str:
    """Normalize an aware ISO 8601 value to UTC seconds; reject naive values."""
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=f"{label}은 ISO 8601 형식이어야 합니다.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HTTPException(status_code=422, detail=f"{label}에는 시간대 정보가 필요합니다.")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _row_to_topic(row: Any, *, facts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    topic = {key: row[key] for key in _TOPIC_FIELDS if key in row.keys()}
    topic["fact_count"] = int(topic.get("fact_count") or 0)
    if facts is not None:
        topic["facts"] = facts
    return topic


def _row_to_episode(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in _EPISODE_FIELDS if key in row.keys()}


def _fact_rows(conn: sqlite3.Connection, topic_id: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,content,source,memory_id,created_at,updated_at FROM memory_topic_facts "
        "WHERE topic_id=? ORDER BY updated_at DESC,id LIMIT ?",
        (topic_id, min(200, max(1, int(limit)))),
    ).fetchall()
    return [dict(row) for row in rows]


def _touch_topic(conn: sqlite3.Connection, topic_id: str, *, now: str) -> None:
    count = int(
        conn.execute(
            "SELECT COUNT(*) FROM memory_topic_facts WHERE topic_id=?", (topic_id,)
        ).fetchone()[0]
    )
    conn.execute(
        "UPDATE memory_topics SET fact_count=?,updated_at=? WHERE id=?",
        (count, now, topic_id),
    )


# --- topics ------------------------------------------------------------------

def find_topic(user_id: str, name: str) -> dict[str, Any] | None:
    key = normalize_topic_key(name)
    if not key:
        return None
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE user_id=? AND key=?",
            (user_id, key),
        ).fetchone()
    return _row_to_topic(row) if row else None


def upsert_topic(
    user_id: str,
    name: str,
    *,
    summary: str | None = None,
    source: str = "사용자 직접 추가",
) -> dict[str, Any]:
    """Create the topic or merge the new summary into the existing one."""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _upsert_topic(conn, user_id, name, summary=summary, source=source)


def _upsert_topic(
    conn: sqlite3.Connection,
    user_id: str,
    name: str,
    *,
    summary: str | None = None,
    source: str = "사용자 직접 추가",
) -> dict[str, Any]:
    """Connection-scoped topic upsert so an approval handler can reuse its transaction."""
    cleaned = _clean_name(name)
    key = normalize_topic_key(cleaned)
    new_summary = _clean_multiline(summary or "", limit=MAX_SUMMARY_CHARS, label="주제 요약")
    now = iso_now()
    row = conn.execute(
        f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE user_id=? AND key=?",
        (user_id, key),
    ).fetchone()
    if row is None:
        topic_id = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO memory_topics(id,user_id,key,name,summary,status,source,fact_count,"
            "created_at,updated_at) VALUES(?,?,?,?,?,'active',?,0,?,?)",
            (topic_id, user_id, key, cleaned, new_summary, str(source)[:100], now, now),
        )
    else:
        topic_id = str(row["id"])
        merged = _merge_summary(str(row["summary"] or ""), new_summary)
        conn.execute(
            "UPDATE memory_topics SET summary=?,updated_at=? WHERE id=? AND user_id=?",
            (merged, now, topic_id, user_id),
        )
    result = conn.execute(
        f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE id=?", (topic_id,)
    ).fetchone()
    return _row_to_topic(result, facts=[])


def _merge_summary(existing: str, addition: str) -> str:
    if not addition:
        return existing
    if not existing:
        return addition[:MAX_SUMMARY_CHARS]
    if addition in existing:
        return existing
    lines = [line.strip() for line in existing.splitlines() if line.strip()]
    if addition.strip() in lines:
        return existing
    combined = existing.rstrip() + "\n" + addition.strip()
    if len(combined) <= MAX_SUMMARY_CHARS:
        return combined
    # Keep the newest additions and drop the oldest lines that no longer fit.
    kept: list[str] = []
    for line in reversed(combined.splitlines()):
        candidate = "\n".join([line, *kept])
        if len(candidate) > MAX_SUMMARY_CHARS:
            break
        kept.insert(0, line)
    return "\n".join(kept)[-MAX_SUMMARY_CHARS:]


def add_topic_fact(
    user_id: str,
    topic_id: str,
    content: str,
    *,
    source: str = "사용자 직접 추가",
    memory_id: str | None = None,
) -> dict[str, Any]:
    """Insert a fact, or refresh the existing fact with the same normalized key."""
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _add_fact(conn, user_id, topic_id, content, source=source, memory_id=memory_id)


def _add_fact(
    conn: sqlite3.Connection,
    user_id: str,
    topic_id: str,
    content: str,
    *,
    source: str = "사용자 직접 추가",
    memory_id: str | None = None,
) -> dict[str, Any]:
    """Connection-scoped fact upsert (used by approval handlers)."""
    cleaned = _clean_multiline(content, limit=MAX_FACT_CHARS, label="주제 기억 내용")
    if not cleaned:
        raise HTTPException(status_code=422, detail="주제 기억 내용이 비어 있습니다.")
    key = _fact_key(cleaned)
    if not key:
        raise HTTPException(status_code=422, detail="주제 기억 내용에 글자가 필요합니다.")
    now = iso_now()
    topic = conn.execute(
        "SELECT id FROM memory_topics WHERE id=? AND user_id=?", (topic_id, user_id)
    ).fetchone()
    if topic is None:
        raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
    existing = conn.execute(
        "SELECT id FROM memory_topic_facts WHERE topic_id=? AND key=?", (topic_id, key)
    ).fetchone()
    if existing is not None:
        fact_id = str(existing["id"])
        conn.execute(
            "UPDATE memory_topic_facts SET content=?,source=?,updated_at=?,"
            "memory_id=COALESCE(?,memory_id) WHERE id=?",
            (cleaned, str(source)[:100], now, memory_id, fact_id),
        )
    else:
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM memory_topic_facts WHERE topic_id=?", (topic_id,)
            ).fetchone()[0]
        )
        if total >= MAX_FACTS_PER_TOPIC:
            raise HTTPException(status_code=429, detail="이 주제에 저장할 수 있는 기억 수를 넘었습니다.")
        fact_id = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO memory_topic_facts(id,topic_id,user_id,content,key,source,memory_id,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (fact_id, topic_id, user_id, cleaned, key, str(source)[:100], memory_id, now, now),
        )
    _touch_topic(conn, topic_id, now=now)
    fact = conn.execute(
        "SELECT id,content,source,memory_id,created_at,updated_at FROM memory_topic_facts WHERE id=?",
        (fact_id,),
    ).fetchone()
    return dict(fact)


def remember_in_topic(
    user_id: str,
    *,
    topic: str,
    content: str,
    summary: str | None = None,
    source: str = "사용자 직접 추가",
    memory_id: str | None = None,
) -> dict[str, Any]:
    """Find-or-create the topic and merge one fact into it in one call."""
    topic_row = upsert_topic(user_id, topic, summary=summary, source=source)
    fact = add_topic_fact(
        user_id, str(topic_row["id"]), content, source=source, memory_id=memory_id
    )
    return {**get_topic(user_id, str(topic_row["id"]), fact_limit=10), "stored_fact": fact}


def list_topics(user_id: str, *, include_archived: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    bounded = min(200, max(1, int(limit)))
    query = f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE user_id=?"
    params: list[Any] = [user_id]
    if not include_archived:
        query += " AND status='active'"
    query += " ORDER BY updated_at DESC,id LIMIT ?"
    params.append(bounded)
    with get_db() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_topic(row) for row in rows]


def get_topic(user_id: str, topic_id: str, *, fact_limit: int = 50) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE id=? AND user_id=?",
            (topic_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
        facts = _fact_rows(conn, topic_id, fact_limit)
    return _row_to_topic(row, facts=facts)


def update_topic(
    user_id: str,
    topic_id: str,
    *,
    name: str | None = None,
    summary: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_TOPIC_COLUMNS} FROM memory_topics WHERE id=? AND user_id=?",
            (topic_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
        fields: list[str] = []
        values: list[Any] = []
        if name is not None:
            cleaned = _clean_name(name)
            key = normalize_topic_key(cleaned)
            clash = conn.execute(
                "SELECT id FROM memory_topics WHERE user_id=? AND key=? AND id<>?",
                (user_id, key, topic_id),
            ).fetchone()
            if clash is not None:
                raise HTTPException(status_code=409, detail="같은 이름의 주제가 이미 있습니다.")
            fields.extend(["name=?", "key=?"])
            values.extend([cleaned, key])
        if summary is not None:
            fields.append("summary=?")
            values.append(_clean_multiline(summary, limit=MAX_SUMMARY_CHARS, label="주제 요약"))
        if status is not None:
            if status not in {"active", "archived"}:
                raise HTTPException(status_code=422, detail="주제 상태는 active 또는 archived여야 합니다.")
            fields.append("status=?")
            values.append(status)
        if not fields:
            return get_topic(user_id, topic_id)
        fields.append("updated_at=?")
        values.append(iso_now())
        values.extend([topic_id, user_id])
        conn.execute(
            f"UPDATE memory_topics SET {', '.join(fields)} WHERE id=? AND user_id=?", values
        )
    return get_topic(user_id, topic_id)


def delete_topic(user_id: str, topic_id: str) -> dict[str, str]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM memory_topics WHERE id=? AND user_id=?", (topic_id, user_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
        conn.execute("DELETE FROM memory_topics WHERE id=? AND user_id=?", (topic_id, user_id))
    return {"status": "deleted"}


def delete_topic_fact(user_id: str, topic_id: str, fact_id: str) -> dict[str, str]:
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id FROM memory_topic_facts WHERE id=? AND topic_id=? AND user_id=?",
            (fact_id, topic_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="주제 기억을 찾을 수 없습니다.")
        conn.execute("DELETE FROM memory_topic_facts WHERE id=? AND user_id=?", (fact_id, user_id))
        _touch_topic(conn, topic_id, now=iso_now())
    return {"status": "deleted"}


def search_topics(user_id: str, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """FTS5 over topic name/summary, then a small fact snippet per topic."""
    cleaned = str(query).strip()
    bounded = min(20, max(1, int(limit)))
    with get_db() as conn:
        rows: list[Any] = []
        fts_match = build_fts_query(cleaned) if cleaned else ""
        if fts_match:
            try:
                rows = conn.execute(
                    f"SELECT {', '.join('t.' + field for field in _TOPIC_FIELDS)},"
                    "bm25(memory_topics_fts) AS bm25_score "
                    "FROM memory_topics_fts JOIN memory_topics t ON t.id=memory_topics_fts.topic_id "
                    "WHERE memory_topics_fts MATCH ? AND t.user_id=? AND t.status='active' "
                    "ORDER BY bm25(memory_topics_fts),t.updated_at DESC LIMIT ?",
                    (fts_match, user_id, bounded),
                ).fetchall()
            except sqlite3.Error:
                logger.warning("topic FTS search failed; falling back to recent topics")
                rows = []
        match_source = "fts"
        if not rows and cleaned:
            escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = conn.execute(
                f"SELECT DISTINCT {', '.join('t.' + field for field in _TOPIC_FIELDS)} FROM memory_topics t "
                "JOIN memory_topic_facts f ON f.topic_id=t.id "
                "WHERE t.user_id=? AND t.status='active' AND f.content LIKE ? ESCAPE '\\' "
                "ORDER BY t.updated_at DESC,t.id LIMIT ?",
                (user_id, f"%{escaped}%", bounded),
            ).fetchall()
            if rows:
                match_source = "facts"
        if not rows:
            match_source = "recent"
            rows = conn.execute(
                f"SELECT {_TOPIC_COLUMNS} FROM memory_topics "
                "WHERE user_id=? AND status='active' ORDER BY updated_at DESC,id LIMIT ?",
                (user_id, bounded),
            ).fetchall()
        topics = []
        for row in rows:
            topic = _row_to_topic(row, facts=_fact_rows(conn, str(row["id"]), 5))
            if "bm25_score" in row.keys():
                topic["score"] = round(-float(row["bm25_score"]), 6)
                topic["match"] = "fts"
            else:
                topic["match"] = match_source
            topics.append(topic)
    return topics


# --- episodes ----------------------------------------------------------------

def record_episode(
    user_id: str,
    *,
    title: str,
    started_at: Any,
    ended_at: Any,
    tldr: str = "",
    body: str = "",
    conversation_id: str | None = None,
    topic_id: str | None = None,
    topic: str | None = None,
    message_count: int = 0,
    source: str = "사용자 직접 추가",
) -> dict[str, Any]:
    start = parse_timestamp(started_at, label="에피소드 시작 시각")
    end = parse_timestamp(ended_at, label="에피소드 종료 시각")
    if end < start:
        raise HTTPException(status_code=422, detail="에피소드 종료 시각은 시작 시각보다 빠를 수 없습니다.")
    cleaned_title = _clean_multiline(title, limit=MAX_EPISODE_TITLE_CHARS, label="에피소드 제목")
    if not cleaned_title:
        raise HTTPException(status_code=422, detail="에피소드 제목이 비어 있습니다.")
    cleaned_tldr = _clean_multiline(tldr, limit=MAX_EPISODE_TLDR_CHARS, label="에피소드 요약")
    resolved_topic_id = topic_id
    if resolved_topic_id is None and topic:
        resolved_topic_id = str(upsert_topic(user_id, topic, source=source)["id"])
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        episode_id = _insert_episode(
            conn,
            user_id,
            title=cleaned_title,
            tldr=cleaned_tldr,
            body=str(body or "")[: config.memory_episode_body_max_chars()],
            started_at=start,
            ended_at=end,
            conversation_id=conversation_id,
            topic_id=resolved_topic_id,
            message_count=message_count,
            source=source,
        )
    return get_episode(user_id, episode_id)


def _insert_episode(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    title: str,
    tldr: str,
    body: str,
    started_at: str,
    ended_at: str,
    conversation_id: str | None = None,
    topic_id: str | None = None,
    message_count: int = 0,
    source: str = "사용자 직접 추가",
) -> str:
    """Connection-scoped episode insert so an approval handler can reuse its transaction."""
    if conversation_id:
        owned = conn.execute(
            "SELECT 1 FROM conversations WHERE id=? AND user_id=?", (conversation_id, user_id)
        ).fetchone()
        if not owned:
            raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    if topic_id:
        owned_topic = conn.execute(
            "SELECT 1 FROM memory_topics WHERE id=? AND user_id=?", (topic_id, user_id)
        ).fetchone()
        if not owned_topic:
            raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
    now = iso_now()
    episode_id = secrets.token_hex(16)
    conn.execute(
        "INSERT INTO memory_episodes(id,user_id,conversation_id,topic_id,title,tldr,body,"
        "started_at,ended_at,message_count,source,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            episode_id, user_id, conversation_id, topic_id, title, tldr, body,
            started_at, ended_at, max(0, int(message_count)), str(source)[:100], now, now,
        ),
    )
    return episode_id


def upsert_conversation_episode(
    user_id: str,
    conversation_id: str,
    *,
    title: str,
    tldr: str,
    started_at: Any,
    ended_at: Any,
    body: str = "",
    message_count: int = 0,
    source: str = "AI 대화 요약",
) -> dict[str, Any] | None:
    """Keep one episode per conversation cutoff so re-compaction updates, not duplicates."""
    try:
        start = parse_timestamp(started_at, label="에피소드 시작 시각")
        end = parse_timestamp(ended_at, label="에피소드 종료 시각")
    except HTTPException:
        return None
    if end < start:
        return None
    now = iso_now()
    body_limit = config.memory_episode_body_max_chars()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM memory_episodes WHERE conversation_id=? AND ended_at=? LIMIT 1",
            (conversation_id, end),
        ).fetchone()
    if existing is None:
        return record_episode(
            user_id,
            title=title,
            started_at=start,
            ended_at=end,
            tldr=tldr,
            body=body[:body_limit],
            conversation_id=conversation_id,
            message_count=message_count,
            source=source,
        )
    episode_id = str(existing["id"])
    with get_db() as conn:
        conn.execute(
            "UPDATE memory_episodes SET title=?,tldr=?,body=?,started_at=?,message_count=?,updated_at=? "
            "WHERE id=? AND user_id=?",
            (
                str(title)[:MAX_EPISODE_TITLE_CHARS],
                str(tldr)[:MAX_EPISODE_TLDR_CHARS],
                str(body)[:body_limit],
                start,
                max(0, int(message_count)),
                now,
                episode_id,
                user_id,
            ),
        )
    return get_episode(user_id, episode_id)


def get_episode(user_id: str, episode_id: str) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute(
            f"SELECT {_EPISODE_COLUMNS} FROM memory_episodes WHERE id=? AND user_id=?",
            (episode_id, user_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="에피소드를 찾을 수 없습니다.")
    return _row_to_episode(row)


def list_episodes(
    user_id: str,
    *,
    start_at: Any = None,
    end_at: Any = None,
    topic_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    return search_episodes(
        user_id, None, start_at=start_at, end_at=end_at, topic_id=topic_id, limit=limit
    )


def search_episodes(
    user_id: str,
    query: str | None,
    *,
    start_at: Any = None,
    end_at: Any = None,
    topic_id: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Keyword search plus an overlapping time window (``start_at``~``end_at``)."""
    bounded = min(50, max(1, int(limit)))
    conditions = ["e.user_id=?"]
    params: list[Any] = [user_id]
    if start_at is not None:
        conditions.append("e.ended_at>=?")
        params.append(parse_timestamp(start_at, label="조회 시작 시각"))
    if end_at is not None:
        conditions.append("e.started_at<=?")
        params.append(parse_timestamp(end_at, label="조회 종료 시각"))
    if topic_id:
        conditions.append("e.topic_id=?")
        params.append(topic_id)
    cleaned = str(query or "").strip()
    fts_match = build_fts_query(cleaned) if cleaned else ""
    where = " AND ".join(conditions)
    with get_db() as conn:
        rows: list[Any] = []
        if fts_match:
            try:
                rows = conn.execute(
                    f"SELECT {', '.join('e.' + field for field in _EPISODE_FIELDS)},"
                    "bm25(memory_episodes_fts) AS bm25_score "
                    "FROM memory_episodes_fts JOIN memory_episodes e ON e.id=memory_episodes_fts.episode_id "
                    f"WHERE memory_episodes_fts MATCH ? AND {where} "
                    "ORDER BY bm25(memory_episodes_fts),e.ended_at DESC LIMIT ?",
                    [fts_match, *params, bounded],
                ).fetchall()
            except sqlite3.Error:
                logger.warning("episode FTS search failed; using the time-ordered list")
                rows = []
        if not rows and not fts_match:
            rows = conn.execute(
                f"SELECT {_EPISODE_COLUMNS} FROM memory_episodes e WHERE {where} "
                "ORDER BY e.ended_at DESC,e.id LIMIT ?",
                [*params, bounded],
            ).fetchall()
        episodes = []
        for row in rows:
            episode = _row_to_episode(row)
            if "bm25_score" in row.keys():
                episode["score"] = round(-float(row["bm25_score"]), 6)
            episodes.append(episode)
    return episodes


def update_episode(user_id: str, episode_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    current = get_episode(user_id, episode_id)
    fields: list[str] = []
    values: list[Any] = []
    started_at = str(current["started_at"])
    ended_at = str(current["ended_at"])
    if "title" in changes and changes["title"] is not None:
        title = _clean_multiline(
            changes["title"], limit=MAX_EPISODE_TITLE_CHARS, label="에피소드 제목"
        )
        if not title:
            raise HTTPException(status_code=422, detail="에피소드 제목이 비어 있습니다.")
        fields.append("title=?")
        values.append(title)
    if "tldr" in changes and changes["tldr"] is not None:
        fields.append("tldr=?")
        values.append(
            _clean_multiline(changes["tldr"], limit=MAX_EPISODE_TLDR_CHARS, label="에피소드 요약")
        )
    if "body" in changes and changes["body"] is not None:
        fields.append("body=?")
        values.append(str(changes["body"])[: config.memory_episode_body_max_chars()])
    if "started_at" in changes and changes["started_at"] is not None:
        started_at = parse_timestamp(changes["started_at"], label="에피소드 시작 시각")
        fields.append("started_at=?")
        values.append(started_at)
    if "ended_at" in changes and changes["ended_at"] is not None:
        ended_at = parse_timestamp(changes["ended_at"], label="에피소드 종료 시각")
        fields.append("ended_at=?")
        values.append(ended_at)
    if "topic_id" in changes:
        topic_id = changes["topic_id"]
        if topic_id:
            with get_db() as conn:
                owned = conn.execute(
                    "SELECT 1 FROM memory_topics WHERE id=? AND user_id=?", (topic_id, user_id)
                ).fetchone()
            if not owned:
                raise HTTPException(status_code=404, detail="주제를 찾을 수 없습니다.")
        fields.append("topic_id=?")
        values.append(topic_id or None)
    if not fields:
        return current
    if ended_at < started_at:
        raise HTTPException(status_code=422, detail="에피소드 종료 시각은 시작 시각보다 빠를 수 없습니다.")
    fields.append("updated_at=?")
    values.append(iso_now())
    values.extend([episode_id, user_id])
    with get_db() as conn:
        conn.execute(
            f"UPDATE memory_episodes SET {', '.join(fields)} WHERE id=? AND user_id=?", values
        )
    return get_episode(user_id, episode_id)


def delete_episode(user_id: str, episode_id: str) -> dict[str, str]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM memory_episodes WHERE id=? AND user_id=?", (episode_id, user_id)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="에피소드를 찾을 수 없습니다.")
        conn.execute("DELETE FROM memory_episodes WHERE id=? AND user_id=?", (episode_id, user_id))
    return {"status": "deleted"}


# --- chat / compaction integration -------------------------------------------

def memory_graph_context(user_id: str, query: str) -> str:
    """Compact topic/episode block for the chat prompt; empty when nothing matches."""
    if not config.memory_topics_enabled():
        return ""
    parts: list[str] = []
    try:
        topics = search_topics(user_id, query, config.memory_topic_top_k())
    except Exception:
        logger.warning("topic context lookup failed")
        topics = []
    topic_lines = []
    for topic in topics:
        if topic.get("match") == "recent":
            continue
        facts = [str(fact["content"]) for fact in topic.get("facts", [])[:3]]
        line = f"- 주제 「{topic['name']}」"
        if topic.get("summary"):
            line += f": {str(topic['summary']).splitlines()[0][:200]}"
        if facts:
            line += " / 최근 기억: " + " · ".join(fact[:120] for fact in facts)
        topic_lines.append(line)
    if topic_lines:
        parts.append("주제별 누적 기억(참고):\n" + "\n".join(topic_lines))
    try:
        episodes = search_episodes(user_id, query, limit=config.memory_episode_top_k())
    except Exception:
        logger.warning("episode context lookup failed")
        episodes = []
    episode_lines = [
        f"- {episode['started_at'][:10]}~{episode['ended_at'][:10]} 「{episode['title']}」: {str(episode['tldr'])[:200]}"
        for episode in episodes
        if episode.get("tldr") or episode.get("title")
    ]
    if episode_lines:
        parts.append("관련 시간축 에피소드(참고):\n" + "\n".join(episode_lines))
    return "\n\n".join(parts)


def episode_from_summary(
    user_id: str,
    conversation_id: str,
    *,
    title: str,
    summary: str,
    message_ids: list[str],
) -> dict[str, Any] | None:
    """Record the summarized message range as an episode; never raise to the caller."""
    if not config.memory_episode_auto_record() or not message_ids:
        return None
    try:
        with get_db() as conn:
            marks = ",".join("?" for _ in message_ids[:400])
            rows = conn.execute(
                f"SELECT created_at FROM messages WHERE conversation_id=? AND id IN ({marks}) "
                "ORDER BY created_at,rowid",
                [conversation_id, *message_ids[:400]],
            ).fetchall()
            transcript_rows = conn.execute(
                f"SELECT role,content FROM messages WHERE conversation_id=? AND id IN ({marks}) "
                "ORDER BY created_at,rowid",
                [conversation_id, *message_ids[:400]],
            ).fetchall()
        if not rows:
            return None
        started_at = str(rows[0]["created_at"])
        ended_at = str(rows[-1]["created_at"])
        if ended_at < started_at:
            started_at, ended_at = ended_at, started_at
        if not title:
            with get_db() as conn:
                conversation = conn.execute(
                    "SELECT title FROM conversations WHERE id=? AND user_id=?",
                    (conversation_id, user_id),
                ).fetchone()
            title = str(conversation["title"]) if conversation else "대화 구간"
        title = f"{title} · {started_at[:10]}"
        body = "\n\n".join(
            f"{row['role']}: {str(row['content'])[:2000]}" for row in transcript_rows
        )[: config.memory_episode_body_max_chars()]
        return upsert_conversation_episode(
            user_id,
            conversation_id,
            title=title,
            tldr=summary,
            started_at=started_at,
            ended_at=ended_at,
            body=body,
            message_count=len(rows),
        )
    except Exception as exc:  # an episode must never break compaction or a chat turn
        logger.warning("episode recording from summary failed (%s)", type(exc).__name__)
        return None


def attach_memory_to_topic(memory_id: str, user_id: str, topic_name: str, content: str) -> str | None:
    """Link an accepted memory to its topic and merge the fact; best-effort."""
    if not config.memory_topics_enabled():
        return None
    try:
        topic = upsert_topic(user_id, topic_name, source="AI 자동 제안")
        fact = add_topic_fact(
            user_id, str(topic["id"]), content, source="AI 제안 (사용자 승인)", memory_id=memory_id
        )
        with get_db() as conn:
            conn.execute(
                "UPDATE memories SET topic_id=? WHERE id=? AND user_id=?",
                (str(topic["id"]), memory_id, user_id),
            )
        return str(fact["id"])
    except Exception as exc:
        logger.warning("memory topic linkage failed (%s)", type(exc).__name__)
        return None


def link_accepted_memory(memory_id: str, user_id: str) -> str | None:
    """When a proposed memory is accepted, merge it into its topic.

    A ``topic_hint`` from the proposal creates the topic only at this point, so a
    discarded proposal leaves no empty topic behind.
    """
    if not config.memory_topics_enabled():
        return None
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT content,topic_id,topic_hint FROM memories WHERE id=? AND user_id=?",
                (memory_id, user_id),
            ).fetchone()
        if row is None:
            return None
        if row["topic_hint"]:
            fact_id = attach_memory_to_topic(
                memory_id, user_id, str(row["topic_hint"]), str(row["content"])
            )
            return fact_id
        if not row["topic_id"]:
            return None
        fact = add_topic_fact(
            user_id,
            str(row["topic_id"]),
            str(row["content"]),
            source="AI 제안 (사용자 승인)",
            memory_id=memory_id,
        )
        with get_db() as conn:
            from app.shared import audit

            audit(conn, user_id, "memory.topic_linked", {"memory_id": memory_id, "fact_id": fact["id"]})
        return str(fact["id"])
    except Exception as exc:
        logger.warning("accepted memory topic merge failed (%s)", type(exc).__name__)
        return None


def topic_name_for_memory(conn: sqlite3.Connection, memory_id: str, user_id: str) -> str | None:
    row = conn.execute(
        "SELECT t.name FROM memories m JOIN memory_topics t ON t.id=m.topic_id "
        "WHERE m.id=? AND m.user_id=?",
        (memory_id, user_id),
    ).fetchone()
    return str(row["name"]) if row else None


def topics_for_memories(conn: sqlite3.Connection, memory_ids: list[str], user_id: str) -> dict[str, str]:
    if not memory_ids:
        return {}
    marks = ",".join("?" for _ in memory_ids[:50])
    rows = conn.execute(
        f"SELECT m.id AS memory_id,t.name AS topic_name FROM memories m "
        f"JOIN memory_topics t ON t.id=m.topic_id WHERE m.user_id=? AND m.id IN ({marks})",
        [user_id, *memory_ids[:50]],
    ).fetchall()
    return {str(row["memory_id"]): str(row["topic_name"]) for row in rows}


def memory_topics_payload(user_id: str, limit: int = 50) -> dict[str, Any]:
    """Convenience payload for the memory screen: topics plus recent episodes."""
    return {
        "topics": list_topics(user_id, limit=limit),
        "episodes": list_episodes(user_id, limit=limit),
    }
