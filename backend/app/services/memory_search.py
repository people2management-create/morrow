from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any

from app import config
from app.database import get_db
from app.services.embeddings import embed_texts
from app.services.ko_morph import has_shared_content_stem
from app.services.memory_index import ensure_memory_vector_store
from app.shared import iso_now

logger = logging.getLogger("morrow.memory.search")
_FTS_TOKEN = re.compile(r"[\w]+", re.UNICODE)
_MEMORY_STOPWORDS = frozenset({
    "내", "내가", "나", "저", "제가", "제", "그", "이", "거", "것", "좀",
    "뭐", "뭘", "뭐야", "뭐가", "어떤", "어떻게", "알려줘", "해줘", "말해줘", "있어", "있나",
    "무엇", "무엇을", "무엇이",
    "그리고", "그런데", "그러나", "하지만", "그래서", "그럼",
    "이것", "그것", "저것", "이거", "그거", "저거", "이게", "그게", "이건", "그건", "저건",
    "나는", "나도", "나만", "나를", "나의", "나에", "나에게", "나한테", "나와", "나랑", "나로",
    "나까지", "나보다", "나처럼", "저는", "저도", "저만", "저를", "저의", "저에게", "저한테",
    "저와", "저랑", "저로", "저까지", "저보다", "저처럼", "제는", "제를", "제의",
    "제게", "제에게", "제한테", "제와", "제랑",
    "걸", "뭔가", "어때", "어떄", "어디", "언제", "누가",
    "은", "는", "이", "가", "을", "를", "에", "에서", "으로", "로", "와", "과", "도", "만", "의",
})
_MEMORY_FIELDS = (
    "id,content,source,created_at,updated_at,kind,status,source_message_id,last_used_at,use_count"
)
_QUALIFIED_MEMORY_FIELDS = (
    "m.id,m.content,m.source,m.created_at,m.updated_at,m.kind,m.status,"
    "m.source_message_id,m.last_used_at,m.use_count"
)


def _fts_query(query: str) -> str:
    """Build a safe unicode61 query after dropping generic Korean query words."""
    terms = list(dict.fromkeys(
        term for term in _FTS_TOKEN.findall(query.casefold())
        if term not in _MEMORY_STOPWORDS
    ))
    return " OR ".join(
        f'"{term.replace(chr(34), chr(34) * 2)}"' + ("*" if len(term) >= 2 else "")
        for term in terms[:64]
    )


def _memory_filter(conn: sqlite3.Connection, memory_ids: list[str], user_id: str) -> dict[str, dict[str, Any]]:
    if not memory_ids:
        return {}
    marks = ",".join("?" for _ in memory_ids)
    rows = conn.execute(
        f"SELECT {_MEMORY_FIELDS} FROM memories "
        f"WHERE id IN ({marks}) AND user_id=? AND status='active'",
        [*memory_ids, user_id],
    ).fetchall()
    return {str(row["id"]): dict(row) for row in rows}


def _memory_fts_match_ids(
    conn: sqlite3.Connection,
    memory_ids: list[str],
    user_id: str,
    fts_match: str,
) -> set[str]:
    if not memory_ids or not fts_match:
        return set()
    marks = ",".join("?" for _ in memory_ids)
    rows = conn.execute(
        "SELECT m.id FROM memories_fts "
        "JOIN memories m ON m.id=memories_fts.memory_id "
        f"WHERE memories_fts MATCH ? AND m.user_id=? AND m.status='active' AND m.id IN ({marks})",
        [fts_match, user_id, *memory_ids],
    ).fetchall()
    return {str(row["id"]) for row in rows}


def _memory_vector_distance_allowed(
    distance: float,
    max_distance: float | None,
    agree_distance: float | None,
    fts_hit: bool,
    stem_hit: bool = False,
    sure_distance: float | None = None,
) -> bool:
    if max_distance is None:
        return True
    if sure_distance is None:
        if distance <= max_distance:
            return True
        return bool(fts_hit and agree_distance is not None and distance <= agree_distance)
    if distance <= sure_distance:
        return True
    if agree_distance is None:
        return bool((fts_hit or stem_hit) and distance <= max_distance)
    return bool((fts_hit or stem_hit) and distance <= agree_distance)


def search_memories(user_id: str, query: str, top_k: int | None = None) -> list[dict[str, Any]]:
    """Hybrid active-memory search using FTS5 and optional sqlite-vec RRF."""
    cleaned = query.strip()
    if not cleaned:
        return []
    limit = min(20, max(1, int(top_k or config.memory_top_k())))
    fts_match = _fts_query(cleaned)
    fts_rows: list[sqlite3.Row] = []
    with get_db() as conn:
        if fts_match:
            fts_rows = conn.execute(
                f"SELECT {_QUALIFIED_MEMORY_FIELDS},bm25(memories_fts) AS bm25_score "
                "FROM memories_fts JOIN memories m ON m.id=memories_fts.memory_id "
                "WHERE memories_fts MATCH ? AND m.user_id=? AND m.status='active' "
                "ORDER BY bm25(memories_fts) LIMIT ?",
                (fts_match, user_id, limit),
            ).fetchall()

        vector_rows: list[tuple[str, float]] = []
        vector_count = 0
        if ensure_memory_vector_store(conn):
            vector_count = int(conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0])
        query_vectors = embed_texts([cleaned], purpose="query") if vector_count else None
        if query_vectors:
            try:
                max_k = min(config.rag_vector_max_k(), vector_count)
                k = min(max(100, limit * 20), max_k)
                max_distance = config.memory_vector_max_distance()
                agree_distance = config.memory_vector_agree_distance()
                sure_distance = config.memory_vector_sure_distance()
                distance_ceiling = max(
                    max_distance if max_distance is not None else 0.0,
                    agree_distance if agree_distance is not None else 0.0,
                ) if max_distance is not None else None
                while k:
                    candidates = conn.execute(
                        "SELECT memory_id,distance FROM memory_vectors "
                        "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                        (json.dumps(query_vectors[0], separators=(",", ":")), k),
                    ).fetchall()
                    distance_ceiling_reached = bool(
                        distance_ceiling is not None
                        and candidates
                        and float(candidates[-1]["distance"]) > distance_ceiling
                    )
                    eligible_ids = [
                        str(row["memory_id"])
                        for row in candidates
                        if max_distance is None
                        or float(row["distance"]) <= max_distance
                        or (
                            agree_distance is not None
                            and float(row["distance"]) <= agree_distance
                        )
                    ]
                    allowed = _memory_filter(conn, eligible_ids, user_id)
                    agreement_floor = sure_distance if sure_distance is not None else max_distance
                    agreement_ceiling = (
                        agree_distance if agree_distance is not None else max_distance
                    )
                    boundary_ids = [
                        str(row["memory_id"])
                        for row in candidates
                        if max_distance is not None
                        and agreement_floor is not None
                        and agreement_ceiling is not None
                        and float(row["distance"]) > agreement_floor
                        and float(row["distance"]) <= agreement_ceiling
                    ]
                    agreement_ids = _memory_fts_match_ids(
                        conn,
                        boundary_ids,
                        user_id,
                        fts_match,
                    )
                    boundary_id_set = set(boundary_ids)
                    stem_ids = {
                        memory_id
                        for memory_id in boundary_id_set
                        if memory_id in allowed
                        and has_shared_content_stem(
                            cleaned, str(allowed[memory_id]["content"])
                        )
                    }
                    vector_rows = [
                        (str(row["memory_id"]), float(row["distance"]))
                        for row in candidates
                        if str(row["memory_id"]) in allowed
                        and _memory_vector_distance_allowed(
                            float(row["distance"]),
                            max_distance,
                            agree_distance,
                            str(row["memory_id"]) in agreement_ids,
                            str(row["memory_id"]) in stem_ids,
                            sure_distance,
                        )
                    ]
                    if (
                        len(vector_rows) >= limit
                        or k >= max_k
                        or distance_ceiling_reached
                        or len(candidates) < k
                    ):
                        break
                    next_k = min(k * 2, max_k)
                    if next_k <= k:
                        break
                    k = next_k
            except sqlite3.Error:
                logger.warning("sqlite-vec memory search failed; using FTS5 only", exc_info=True)

        fused: dict[str, dict[str, Any]] = {}
        for rank, row in enumerate(fts_rows, 1):
            item = dict(row)
            item.pop("bm25_score", None)
            item["rrf_score"] = 1.0 / (60 + rank)
            fused[str(item["id"])] = item

        vector_ids = [memory_id for memory_id, _ in vector_rows]
        vector_items = _memory_filter(conn, vector_ids, user_id)
        for rank, (memory_id, distance) in enumerate(vector_rows, 1):
            item = fused.get(memory_id)
            if item is None:
                item = vector_items.get(memory_id)
                if item is None:
                    continue
                item["rrf_score"] = 0.0
                fused[memory_id] = item
            item["rrf_score"] += 1.0 / (60 + rank)
            item["vector_distance"] = distance

    ordered = sorted(
        fused.values(),
        key=lambda item: (
            float(item["rrf_score"]), str(item["updated_at"]), str(item["id"])
        ),
        reverse=True,
    )[:limit]
    return [
        {**item, "score": round(float(item.pop("rrf_score")), 8)}
        for item in ordered
    ]


def recent_active_memories(user_id: str, limit: int | None = None) -> list[dict[str, Any]]:
    """Return the existing recent-memory fallback, restricted to active rows."""
    requested = config.memory_fallback_recent() if limit is None else int(limit)
    bounded = min(100, max(0, requested))
    if bounded == 0:
        return []
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {_MEMORY_FIELDS} FROM memories "
            "WHERE user_id=? AND status='active' ORDER BY updated_at DESC,id LIMIT ?",
            (user_id, bounded),
        ).fetchall()
    return [dict(row) for row in rows]


def record_memory_usage(user_id: str, memory_ids: list[str]) -> None:
    """Update usage metadata only for active memories owned by this user."""
    unique_ids = list(dict.fromkeys(str(memory_id) for memory_id in memory_ids))[:20]
    if not unique_ids:
        return
    marks = ",".join("?" for _ in unique_ids)
    with get_db() as conn:
        conn.execute(
            "UPDATE memories SET last_used_at=?,use_count=use_count+1 "
            f"WHERE user_id=? AND status='active' AND id IN ({marks})",
            [iso_now(), user_id, *unique_ids],
        )
