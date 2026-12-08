from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from app import config
from app.database import get_db
from app.services.chunking import chunk_document
from app.services.embeddings import add_open_listener, add_recovery_listener, circuit_state, embed_texts
from app.shared import iso_now
from app.services.rag_judge import submit_shadow_judgement

logger = logging.getLogger("morrow.rag")
_FTS_TOKEN = re.compile(r"[\w]+", re.UNICODE)
_VECTOR_TABLE = "document_chunk_vectors"
_VECTOR_STORE_CACHE_TTL_SECONDS = 60.0
_vector_store_cache_lock = threading.Lock()
_vector_store_cache: tuple[str, float, bool] | None = None
_document_backfill_lock = threading.Lock()
_backfill_runner_lock = threading.Lock()
_backfill_hooks_lock = threading.Lock()
_backfill_hooks: list[Callable[[], int]] = []
_warned_backfill_hooks: set[int] = set()
_scheduled_backfill_lock = threading.Lock()
_scheduled_backfill_thread: threading.Thread | None = None
_scheduler_lock = threading.Lock()
_periodic_stop_event: threading.Event | None = None
_periodic_thread: threading.Thread | None = None
_probe_timer_lock = threading.Lock()
_probe_timer: threading.Timer | None = None
_probe_backoff_seconds: float | None = None
_probe_timer_factory = threading.Timer
_probe_clock: Callable[[], float] = time.monotonic
_probe_running = False
_runtime_stopping = threading.Event()
_warning_lock = threading.Lock()
_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    with _warning_lock:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning(message, *args)


def _load_vector_store(conn: sqlite3.Connection, *, create: bool = False) -> bool:
    """Load sqlite-vec only when available; FTS5 remains the required fallback."""
    try:
        import sqlite_vec

        enable_extension = getattr(conn, "enable_load_extension", None)
        if not callable(enable_extension):
            _warn_once(
                "sqlite_vec_extension_api",
                "sqlite-vec unavailable; using FTS5 only (connection has no enable_load_extension)",
            )
            return False
        enable_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            enable_extension(False)
        if create:
            dim = config.embeddings_dim()
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {_VECTOR_TABLE} USING vec0("
                f"embedding float[{dim}], +chunk_id text)"
            )
        return True
    except Exception as exc:
        _warn_once(
            "sqlite_vec_load",
            "sqlite-vec unavailable; using FTS5 only (%s: %s)",
            type(exc).__name__,
            str(exc),
        )
        return False


def vector_store_available(conn: sqlite3.Connection | None = None) -> bool:
    """Report sqlite-vec availability, caching standalone checks for 60 seconds."""
    global _vector_store_cache
    if conn is not None:
        return _load_vector_store(conn)
    with _vector_store_cache_lock:
        now = time.monotonic()
        cache_key = str(Path(config.DB_PATH).resolve())
        if (
            _vector_store_cache is not None
            and _vector_store_cache[0] == cache_key
            and now < _vector_store_cache[1]
        ):
            return _vector_store_cache[2]
        try:
            with get_db() as owned_conn:
                available = _load_vector_store(owned_conn)
        except Exception as exc:
            _warn_once(
                "vector_store_check",
                "sqlite-vec availability check failed; using FTS5 only (%s)",
                type(exc).__name__,
            )
            available = False
        _vector_store_cache = (
            cache_key,
            time.monotonic() + _VECTOR_STORE_CACHE_TTL_SECONDS,
            available,
        )
        return available


def _delete_vectors(
    conn: sqlite3.Connection, chunk_ids: list[str], *, vector_store_loaded: bool = False
) -> None:
    if not chunk_ids or (not vector_store_loaded and not _load_vector_store(conn)):
        return
    marks = ",".join("?" for _ in chunk_ids)
    try:
        rows = conn.execute(
            f"SELECT rowid FROM {_VECTOR_TABLE} WHERE chunk_id IN ({marks})", chunk_ids
        ).fetchall()
        for row in rows:
            conn.execute(f"DELETE FROM {_VECTOR_TABLE} WHERE rowid=?", (row[0],))
    except sqlite3.Error:
        logger.debug("could not remove optional vector rows", exc_info=True)


def delete_document_vectors(conn: sqlite3.Connection, document_id: str) -> None:
    """Remove optional vectors before document/chunk rows are cascade-deleted."""
    if not _load_vector_store(conn):
        return
    chunk_ids = [row[0] for row in conn.execute(
        "SELECT id FROM document_chunks WHERE document_id=?", (document_id,)
    ).fetchall()]
    _delete_vectors(conn, chunk_ids, vector_store_loaded=True)


def delete_user_vectors(conn: sqlite3.Connection, user_id: str) -> None:
    """Clean the optional vector table before an account's documents cascade."""
    if not _load_vector_store(conn):
        return
    chunk_ids = [row[0] for row in conn.execute(
        "SELECT id FROM document_chunks WHERE user_id=?", (user_id,)
    ).fetchall()]
    _delete_vectors(conn, chunk_ids, vector_store_loaded=True)


def _mark_failed(document_id: str, user_id: str) -> None:
    try:
        with get_db() as conn:
            conn.execute(
                "UPDATE documents SET index_status='failed', indexed_at=NULL WHERE id=? AND user_id=?",
                (document_id, user_id),
            )
    except sqlite3.Error:
        logger.exception("could not mark document %s index as failed", document_id)


def index_document(document_id: str, user_id: str) -> dict[str, Any]:
    """Build chunks and FTS first; add vectors opportunistically."""
    try:
        with get_db() as conn:
            doc = conn.execute(
                "SELECT id,user_id,extracted_text,pages_json FROM documents WHERE id=? AND user_id=?",
                (document_id, user_id),
            ).fetchone()
        if not doc:
            return {"index_status": "missing", "chunks": 0, "vector_indexed": False}

        try:
            pages = json.loads(doc["pages_json"] or "[]")
            if not isinstance(pages, list):
                pages = []
        except (TypeError, json.JSONDecodeError):
            pages = []
        chunks = chunk_document(
            str(doc["extracted_text"] or ""),
            pages,
            chunk_tokens=config.rag_chunk_tokens(),
            overlap=config.rag_chunk_overlap(),
        )
        vectors = embed_texts([item["text"] for item in chunks], purpose="index") if chunks else None

        with get_db() as conn:
            current = conn.execute(
                "SELECT id FROM documents WHERE id=? AND user_id=?", (document_id, user_id)
            ).fetchone()
            if not current:
                return {"index_status": "missing", "chunks": 0, "vector_indexed": False}
            old_ids = [row[0] for row in conn.execute(
                "SELECT id FROM document_chunks WHERE document_id=?", (document_id,)
            ).fetchall()]
            has_vectors_to_write = bool(vectors and len(vectors) == len(chunks))
            vector_store_loaded = False
            if has_vectors_to_write:
                vector_store_loaded = _load_vector_store(conn, create=True)
            elif old_ids:
                vector_store_loaded = _load_vector_store(conn)
            if old_ids and vector_store_loaded:
                _delete_vectors(conn, old_ids, vector_store_loaded=True)
            conn.execute("DELETE FROM document_chunks WHERE document_id=?", (document_id,))

            now = iso_now()
            saved_ids: list[str] = []
            for item in chunks:
                chunk_id = secrets.token_hex(16)
                saved_ids.append(chunk_id)
                conn.execute(
                    "INSERT INTO document_chunks(id,document_id,user_id,ord,page,text,token_count,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (chunk_id, document_id, user_id, item["ord"], item["page"], item["text"], item["token_count"], now),
                )

            vector_indexed = False
            if has_vectors_to_write and vector_store_loaded:
                try:
                    for chunk_id, vector in zip(saved_ids, vectors):
                        conn.execute(
                            f"INSERT INTO {_VECTOR_TABLE}(embedding,chunk_id) VALUES(?,?)",
                            (json.dumps(vector, separators=(",", ":")), chunk_id),
                        )
                    vector_indexed = True
                except sqlite3.Error:
                    # Roll back only the optional vector writes; FTS chunks are
                    # already useful and must not make upload/indexing fail.
                    _delete_vectors(conn, saved_ids, vector_store_loaded=True)
                    logger.warning("sqlite-vec insert failed; document remains FTS-searchable", exc_info=True)
            conn.execute(
                "UPDATE documents SET index_status='ready', indexed_at=? WHERE id=? AND user_id=?",
                (now, document_id, user_id),
            )
        return {"index_status": "ready", "chunks": len(chunks), "vector_indexed": vector_indexed}
    except Exception as exc:
        logger.warning("document indexing failed for %s (%s)", document_id, type(exc).__name__, exc_info=True)
        _mark_failed(document_id, user_id)
        return {"index_status": "failed", "chunks": 0, "vector_indexed": False}


def backfill_missing_vectors(limit: int | None = None) -> int:
    """Run one bounded document-vector backfill; concurrent calls return immediately."""
    if not _document_backfill_lock.acquire(blocking=False):
        return 0
    try:
        return _backfill_missing_vectors(limit)
    finally:
        _document_backfill_lock.release()


def _backfill_missing_vectors(limit: int | None = None) -> int:
    """Reindex a bounded number of documents whose chunks lack vector rows."""
    requested_limit = config.rag_vector_backfill_limit() if limit is None else int(limit)
    max_documents = min(1000, max(1, requested_limit))
    try:
        with get_db() as conn:
            if not _load_vector_store(conn, create=True):
                return 0
            pending = [tuple(row) for row in conn.execute(
                "SELECT d.id,d.user_id FROM documents d "
                "WHERE EXISTS (SELECT 1 FROM document_chunks c WHERE c.document_id=d.id AND c.user_id=d.user_id "
                f"AND NOT EXISTS (SELECT 1 FROM {_VECTOR_TABLE} v WHERE v.chunk_id=c.id)) "
                "ORDER BY d.created_at LIMIT ?",
                (max_documents,),
            ).fetchall()]
    except Exception:
        logger.warning("vector backfill could not enumerate documents", exc_info=True)
        return 0

    vectorized = 0
    for document_id, user_id in pending:
        result = index_document(str(document_id), str(user_id))
        vectorized += int(bool(result.get("vector_indexed")))
    logger.info(
        "document vector backfill finished: attempted=%s vectorized=%s",
        len(pending),
        vectorized,
    )
    return vectorized


def register_backfill_hook(fn: Callable[[], int]) -> None:
    """Register an additional best-effort backfill hook, such as G1 memory vectors."""
    with _backfill_hooks_lock:
        if not any(existing == fn for existing in _backfill_hooks):
            _backfill_hooks.append(fn)


def _run_backfill_hooks() -> None:
    with _backfill_hooks_lock:
        hooks = tuple(_backfill_hooks)
    for hook in hooks:
        try:
            hook()
        except Exception as exc:
            hook_id = id(hook)
            with _backfill_hooks_lock:
                first_failure = hook_id not in _warned_backfill_hooks
                _warned_backfill_hooks.add(hook_id)
            if first_failure:
                logger.warning("RAG backfill hook failed (%s)", type(exc).__name__)


def _run_backfill_if_ready() -> bool:
    if _runtime_stopping.is_set() or not config.embeddings_api_base():
        return False
    if circuit_state() in {"disabled", "open"} or not vector_store_available():
        return False
    if not _backfill_runner_lock.acquire(blocking=False):
        return False
    try:
        if _runtime_stopping.is_set() or circuit_state() in {"disabled", "open"}:
            return False
        backfill_missing_vectors()
        _run_backfill_hooks()
        return True
    finally:
        _backfill_runner_lock.release()


def _pending_backfill_exists() -> bool:
    """Check for missing document or active-memory vectors without contacting embeddings."""
    try:
        with get_db() as conn:
            if not _load_vector_store(conn, create=True):
                return False
            document_pending = conn.execute(
                "SELECT 1 FROM document_chunks c "
                f"WHERE NOT EXISTS (SELECT 1 FROM {_VECTOR_TABLE} v WHERE v.chunk_id=c.id) LIMIT 1"
            ).fetchone()
            has_active_memory = conn.execute(
                "SELECT 1 FROM memories WHERE status='active' LIMIT 1"
            ).fetchone() is not None
            memory_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vectors'"
            ).fetchone() is not None
            memory_pending = has_active_memory and (
                not memory_table
                or conn.execute(
                    "SELECT 1 FROM memories m WHERE m.status='active' AND NOT EXISTS "
                    "(SELECT 1 FROM memory_vectors v WHERE v.memory_id=m.id) LIMIT 1"
                ).fetchone() is not None
            )
            return document_pending is not None or memory_pending is not None
    except (sqlite3.Error, OSError):
        logger.debug("could not inspect pending RAG vectors", exc_info=True)
        return False


def _cancel_probe_timer() -> None:
    global _probe_timer
    with _probe_timer_lock:
        timer = _probe_timer
        _probe_timer = None
    if timer is not None:
        timer.cancel()


def _schedule_probe_timer(delay_seconds: float, *, reset_backoff: bool = False) -> None:
    global _probe_timer, _probe_backoff_seconds
    if _runtime_stopping.is_set() or not config.embeddings_api_base():
        return
    with _probe_timer_lock:
        if reset_backoff:
            _probe_backoff_seconds = config.embeddings_breaker_seconds()
        if _probe_timer is not None and _probe_timer.is_alive():
            return
        timer = _probe_timer_factory(max(0.0, delay_seconds), _run_probe_timer)
        timer.daemon = True
        _probe_timer = timer
        timer.start()


def _run_probe_timer() -> None:
    global _probe_timer, _probe_backoff_seconds, _probe_running
    with _probe_timer_lock:
        _probe_timer = None
    if _runtime_stopping.is_set() or circuit_state() in {"disabled", "closed"}:
        return
    if not _pending_backfill_exists():
        return
    _probe_running = True
    try:
        result = embed_texts(["ping"], purpose="query")
        if result is None and circuit_state() == "open":
            with _probe_timer_lock:
                current = _probe_backoff_seconds or config.embeddings_breaker_seconds()
                _probe_backoff_seconds = min(current * 2.0, config.rag_backfill_probe_max_seconds())
                next_delay = _probe_backoff_seconds
            _schedule_probe_timer(next_delay)
    finally:
        _probe_running = False


def _schedule_backfill() -> None:
    global _scheduled_backfill_thread
    if _runtime_stopping.is_set():
        return
    with _scheduled_backfill_lock:
        if _scheduled_backfill_thread is not None and _scheduled_backfill_thread.is_alive():
            return
        worker = threading.Thread(
            target=_run_backfill_if_ready,
            name="rag-vector-backfill",
            daemon=True,
        )
        _scheduled_backfill_thread = worker
        worker.start()


def _on_embedding_recovered() -> None:
    """Recovery listeners must return quickly; the backfill runs on its own thread."""
    _schedule_backfill()


def _on_embedding_opened(opened_until: float) -> None:
    """Wake once after the cooldown; pending work is checked before pinging."""
    if _probe_running:
        return
    delay = max(0.0, opened_until - _probe_clock()) + 1.0
    _schedule_probe_timer(delay, reset_backoff=True)


def _periodic_backfill_loop(stop_event: threading.Event, interval_seconds: int) -> None:
    while not stop_event.wait(interval_seconds):
        _run_backfill_if_ready()


def start_backfill_scheduler() -> bool:
    """Start the optional periodic daemon; a zero interval leaves it disabled."""
    global _periodic_stop_event, _periodic_thread
    interval_seconds = config.rag_backfill_interval_seconds()
    with _scheduler_lock:
        _runtime_stopping.clear()
        if interval_seconds == 0:
            return False
        if _periodic_thread is not None and _periodic_thread.is_alive():
            return True
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_periodic_backfill_loop,
            args=(stop_event, interval_seconds),
            name="rag-periodic-backfill",
            daemon=True,
        )
        _periodic_stop_event = stop_event
        _periodic_thread = thread
        thread.start()
        return True


def stop_backfill_scheduler() -> None:
    """Signal the periodic worker and let it exit promptly during app shutdown."""
    global _periodic_stop_event, _periodic_thread
    _runtime_stopping.set()
    _cancel_probe_timer()
    with _scheduler_lock:
        stop_event = _periodic_stop_event
        thread = _periodic_thread
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=5.0)
        if thread.is_alive():
            logger.warning("periodic RAG backfill worker did not stop within 5 seconds")
    with _scheduled_backfill_lock:
        scheduled_worker = _scheduled_backfill_thread
    if scheduled_worker is not None and scheduled_worker is not threading.current_thread():
        scheduled_worker.join(timeout=5.0)
        if scheduled_worker.is_alive():
            logger.warning("recovery RAG backfill worker did not stop within 5 seconds")
    with _scheduler_lock:
        if _periodic_thread is thread and (thread is None or not thread.is_alive()):
            _periodic_thread = None
            _periodic_stop_event = None


add_recovery_listener(_on_embedding_recovered)
add_open_listener(_on_embedding_opened)


def reindex_pending_documents() -> None:
    """Best-effort startup reindex and asynchronous vector backfill."""
    try:
        with get_db() as conn:
            vectors_available = vector_store_available(conn)
            pending = [tuple(row) for row in conn.execute(
                "SELECT id,user_id FROM documents WHERE index_status IN ('pending','failed') ORDER BY created_at"
            ).fetchall()]
        logger.info("document vector store available: %s", vectors_available)
        for document_id, user_id in pending:
            index_document(str(document_id), str(user_id))

        if config.embeddings_api_base() and vectors_available and circuit_state() != "open":
            _schedule_backfill()
    except Exception:
        logger.warning("startup document reindex did not complete", exc_info=True)


def _fts_query(query: str) -> str:
    terms = list(dict.fromkeys(_FTS_TOKEN.findall(query)))
    # Quoting each extracted token prevents user/model text from becoming FTS
    # operators while still allowing Korean words to match unicode61 terms.
    return " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:64])


def _document_filter(document_ids: list[str] | None, alias: str = "c") -> tuple[str, list[str]]:
    if document_ids is None:
        return "", []
    if not document_ids:
        return " AND 1=0", []
    marks = ",".join("?" for _ in document_ids)
    return f" AND {alias}.document_id IN ({marks})", document_ids


def _snippet(text: str, query: str, max_chars: int = 300) -> str:
    """Keep the matching query in the returned excerpt when it is near a chunk edge."""
    if len(text) <= max_chars:
        return text
    folded = text.casefold()
    terms = sorted(_FTS_TOKEN.findall(query), key=len, reverse=True)
    position = next((found for term in terms if (found := folded.find(term.casefold())) >= 0), -1)
    start = max(0, position - max_chars // 3) if position >= 0 else 0
    return text[start:start + max_chars]


def _select_chunk_rows(conn: sqlite3.Connection, chunk_ids: list[str], user_id: str, document_ids: list[str] | None) -> dict[str, dict[str, Any]]:
    if not chunk_ids:
        return {}
    marks = ",".join("?" for _ in chunk_ids)
    doc_sql, doc_params = _document_filter(document_ids)
    rows = conn.execute(
        "SELECT c.id,c.document_id,c.user_id,c.ord,c.page,c.text,d.file_name "
        "FROM document_chunks c JOIN documents d ON d.id=c.document_id "
        f"WHERE c.id IN ({marks}) AND c.user_id=? AND d.user_id=?{doc_sql}",
        [*chunk_ids, user_id, user_id, *doc_params],
    ).fetchall()
    return {str(row["id"]): dict(row) for row in rows}


def search_documents(
    query: str,
    user_id: str,
    document_ids: list[str] | None = None,
    top_k: int | None = None,
) -> list[dict[str, Any]]:
    """Hybrid BM25/vector search fused with reciprocal-rank fusion."""
    cleaned = query.strip()
    if not cleaned or (document_ids is not None and not document_ids):
        return []
    limit = min(20, max(1, int(top_k or config.rag_top_k())))
    fts_match = _fts_query(cleaned)
    doc_sql, doc_params = _document_filter(document_ids)
    bm25_rows: list[sqlite3.Row] = []
    with get_db() as conn:
        if fts_match:
            bm25_rows = conn.execute(
                "SELECT c.id,c.document_id,c.user_id,c.ord,c.page,c.text,d.file_name,"
                "bm25(chunks_fts) AS bm25_score "
                "FROM chunks_fts JOIN document_chunks c ON c.id=chunks_fts.chunk_id "
                "JOIN documents d ON d.id=c.document_id "
                "WHERE chunks_fts MATCH ? AND c.user_id=? AND d.user_id=?" + doc_sql +
                " ORDER BY bm25(chunks_fts) LIMIT ?",
                [fts_match, user_id, user_id, *doc_params, limit],
            ).fetchall()

        vector_rows: list[tuple[str, float]] = []
        query_vectors = embed_texts([cleaned], purpose="query")
        if query_vectors and _load_vector_store(conn):
            try:
                vector_count = int(conn.execute(f"SELECT COUNT(*) FROM {_VECTOR_TABLE}").fetchone()[0])
                max_k = min(config.rag_vector_max_k(), vector_count)
                k = min(max(100, limit * 20), max_k)
                max_distance = config.rag_vector_max_distance()
                while k:
                    candidates = conn.execute(
                        f"SELECT chunk_id,distance FROM {_VECTOR_TABLE} "
                        "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                        (json.dumps(query_vectors[0], separators=(",", ":")), k),
                    ).fetchall()
                    if not candidates:
                        break
                    farthest_distance = float(candidates[-1]["distance"])
                    distance_cutoff_reached = (
                        max_distance is not None and farthest_distance > max_distance
                    )
                    if max_distance is not None:
                        candidates = [row for row in candidates if float(row["distance"]) <= max_distance]
                    candidate_ids = [str(row["chunk_id"]) for row in candidates]
                    allowed = _select_chunk_rows(conn, candidate_ids, user_id, document_ids)
                    vector_rows = [
                        (str(row["chunk_id"]), float(row["distance"]))
                        for row in candidates if str(row["chunk_id"]) in allowed
                    ]
                    if len(vector_rows) >= limit or k >= max_k or distance_cutoff_reached:
                        break
                    next_k = min(k * 2, max_k)
                    if next_k <= k:
                        break
                    k = next_k
            except sqlite3.Error:
                logger.warning("sqlite-vec search failed; using BM25 only", exc_info=True)

        fused: dict[str, dict[str, Any]] = {}
        for rank, row in enumerate(bm25_rows, 1):
            item = dict(row)
            item["rrf_score"] = 1.0 / (60 + rank)
            fused[str(item["id"])] = item
        vector_ids = [chunk_id for chunk_id, _ in vector_rows]
        vector_items = _select_chunk_rows(conn, vector_ids, user_id, document_ids)
        for rank, (chunk_id, distance) in enumerate(vector_rows, 1):
            item = fused.get(chunk_id)
            if item is None:
                item = vector_items.get(chunk_id)
                if item is None:
                    continue
                item["rrf_score"] = 0.0
                fused[chunk_id] = item
            item["rrf_score"] += 1.0 / (60 + rank)
            item["vector_distance"] = distance

    ordered = sorted(fused.values(), key=lambda item: (-item["rrf_score"], item["ord"], item["id"]))[:limit]
    chunk_max_chars = config.rag_chunk_max_chars()
    results = []
    for item in ordered:
        text = str(item["text"])[:chunk_max_chars]
        results.append({
            "chunk_id": item["id"],
            "document_id": item["document_id"],
            "title": item["file_name"],
            "page": item["page"],
            "chunk_number": int(item["ord"]) + 1,
            "text": text,
            "snippet": _snippet(text, cleaned),
            "score": round(float(item["rrf_score"]), 8),
        })
    try:
        submit_shadow_judgement(cleaned, user_id, results)
    except Exception:
        # The optional shadow observer must never change a successful search.
        logger.warning("RAG judge shadow hook failed; returning search results unchanged")
    return results
