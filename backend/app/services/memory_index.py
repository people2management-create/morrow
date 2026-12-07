from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from app import config
from app.database import get_db
from app.services import rag
from app.services.embeddings import embed_texts

logger = logging.getLogger("morrow.memory.index")
_VECTOR_TABLE = "memory_vectors"


def ensure_memory_vector_store(conn: sqlite3.Connection, *, create: bool = False) -> bool:
    """Load sqlite-vec lazily and optionally create the memory vector table."""
    if not rag._load_vector_store(conn, create=create):
        return False
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_VECTOR_TABLE,)
    ).fetchone()
    if not exists:
        if not create:
            return False
        dimension = config.embeddings_dim()
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {_VECTOR_TABLE} USING vec0("
            f"embedding float[{dimension}], +memory_id text)"
        )
    return True


def _delete_memory_vector_ids(
    conn: sqlite3.Connection, memory_ids: list[str], *, vector_store_loaded: bool = False
) -> None:
    if not memory_ids:
        return
    if not vector_store_loaded and not ensure_memory_vector_store(conn):
        return
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_VECTOR_TABLE,)
    ).fetchone()
    if not exists:
        return
    marks = ",".join("?" for _ in memory_ids)
    try:
        rows = conn.execute(
            f"SELECT rowid FROM {_VECTOR_TABLE} WHERE memory_id IN ({marks})", memory_ids
        ).fetchall()
        for row in rows:
            conn.execute(f"DELETE FROM {_VECTOR_TABLE} WHERE rowid=?", (row[0],))
    except sqlite3.Error:
        logger.debug("could not remove optional memory vector rows", exc_info=True)


def delete_memory_vectors(conn: sqlite3.Connection, memory_id: str) -> None:
    """Best-effort vector cleanup before a memory row is changed or deleted."""
    _delete_memory_vector_ids(conn, [memory_id])


def delete_user_memory_vectors(conn: sqlite3.Connection, user_id: str) -> None:
    """Remove vectors for every memory owned by an account before its cascade delete."""
    memory_ids = [
        str(row[0])
        for row in conn.execute("SELECT id FROM memories WHERE user_id=?", (user_id,)).fetchall()
    ]
    _delete_memory_vector_ids(conn, memory_ids)


def index_memory(memory_id: str, user_id: str) -> bool:
    """Index one active memory if embeddings and sqlite-vec are available."""
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT content FROM memories WHERE id=? AND user_id=? AND status='active'",
                (memory_id, user_id),
            ).fetchone()
        if not row:
            return False

        content = str(row["content"])
        vectors = embed_texts([content], purpose="index")
        if not vectors or len(vectors) != 1:
            return False

        with get_db() as conn:
            current = conn.execute(
                "SELECT content FROM memories WHERE id=? AND user_id=? AND status='active'",
                (memory_id, user_id),
            ).fetchone()
            if not current or str(current["content"]) != content:
                return False
            if not ensure_memory_vector_store(conn, create=True):
                return False
            _delete_memory_vector_ids(conn, [memory_id], vector_store_loaded=True)
            conn.execute(
                f"INSERT INTO {_VECTOR_TABLE}(embedding,memory_id) VALUES(?,?)",
                (json.dumps(vectors[0], separators=(",", ":")), memory_id),
            )
        return True
    except Exception as exc:
        logger.warning("memory vector indexing failed (%s)", type(exc).__name__)
        return False


def backfill_missing_memory_vectors(limit: int | None = None) -> int:
    """Index a bounded batch of active memories that do not have vectors yet."""
    if not config.embeddings_api_base():
        return 0
    requested_limit = config.memory_backfill_limit() if limit is None else int(limit)
    batch_limit = min(1000, max(1, requested_limit))
    try:
        with get_db() as conn:
            if not ensure_memory_vector_store(conn, create=True):
                return 0
            pending = [
                (str(row[0]), str(row[1]))
                for row in conn.execute(
                    "SELECT m.id,m.user_id FROM memories m "
                    "WHERE m.status='active' AND NOT EXISTS ("
                    f"SELECT 1 FROM {_VECTOR_TABLE} v WHERE v.memory_id=m.id) "
                    "ORDER BY m.created_at,m.id LIMIT ?",
                    (batch_limit,),
                ).fetchall()
            ]
    except Exception:
        logger.warning("memory vector backfill could not enumerate memories", exc_info=True)
        return 0

    indexed = sum(int(index_memory(memory_id, user_id)) for memory_id, user_id in pending)
    logger.info(
        "memory vector backfill finished: attempted=%s indexed=%s",
        len(pending),
        indexed,
    )
    return indexed

rag.register_backfill_hook(backfill_missing_memory_vectors)
