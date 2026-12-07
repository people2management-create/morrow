from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from app import config, database
from app.routers import chat as chat_routes
from app.services import embeddings, rag
from app.shared import ChatInput
from app.tools.base import ToolContext
from app.tools.builtin import build_registry


def _require_sqlite_vec():
    try:
        import sqlite_vec
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")
    return sqlite_vec


def _setup(tmp_path, monkeypatch, *, embeddings_enabled: bool = False) -> str:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "track-a.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    if embeddings_enabled:
        monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-embeddings.test/v1")
    else:
        monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    monkeypatch.delenv("EMBEDDINGS_API_KEY", raising=False)
    database.init_db()
    user_id = "track-a-user"
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (user_id, "track-a@example.test", "fake-hash", "2026-12-07T00:00:00+00:00"),
        )
    config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return user_id


def _insert_document(user_id: str, document_id: str, text: str) -> None:
    path = config.UPLOAD_DIR / f"{document_id}.txt"
    path.write_text(text, encoding="utf-8")
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO documents(id,user_id,file_name,mime_type,size_bytes,stored_path,extracted_text,pages_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (document_id, user_id, f"{document_id}.txt", "text/plain", len(text.encode()), str(path), text, "[]", "2026-12-07T00:00:00+00:00"),
        )


def test_vector_extension_is_enabled_only_around_load(monkeypatch):
    calls = []

    class FakeConnection:
        enabled = False

        def enable_load_extension(self, enabled):
            self.enabled = enabled
            calls.append(("enable", enabled))

    def fake_load(conn):
        calls.append(("load", conn.enabled))
        assert conn.enabled is True

    monkeypatch.setitem(sys.modules, "sqlite_vec", SimpleNamespace(load=fake_load))
    assert rag._load_vector_store(FakeConnection()) is True
    assert calls == [("enable", True), ("load", True), ("enable", False)]


def test_strict_sqlite_connection_requires_extension_enable_before_vector_index_and_search(tmp_path, monkeypatch):
    _require_sqlite_vec()
    user_id = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    _insert_document(user_id, "strict-vector-doc", "전문 검색 본문입니다.")
    monkeypatch.setattr(rag, "embed_texts", lambda texts, *, purpose="index": [[1.0, 0.0, 0.0] for _ in texts])

    class StrictConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.extension_enabled = False

        def enable_load_extension(self, enabled):
            self.extension_enabled = enabled
            return super().enable_load_extension(enabled)

        def load_extension(self, path, *args):
            if not self.extension_enabled:
                raise sqlite3.OperationalError("not authorized")
            return super().load_extension(path, *args)

    @contextmanager
    def strict_get_db():
        conn = sqlite3.connect(config.DB_PATH, timeout=15, factory=StrictConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    monkeypatch.setattr(rag, "get_db", strict_get_db)
    indexed = rag.index_document("strict-vector-doc", user_id)
    assert indexed["index_status"] == "ready" and indexed["vector_indexed"] is True

    # This query has no FTS match: a result with vector_distance proves the
    # strict connection loaded and actually queried sqlite-vec.
    hits = rag.search_documents("qzxv-only-never-in-document", user_id)
    assert hits and hits[0]["document_id"] == "strict-vector-doc"


def test_search_passes_full_bounded_chunk_to_chat_and_document_tools(tmp_path, monkeypatch):
    user_id = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "rag_chunk_tokens", lambda: 4000)
    monkeypatch.setattr(config, "rag_chunk_overlap", lambda: 0)
    phrase = "tailonlyproof"
    body = ("앞부분 " * 260) + f"{phrase} " + ("뒷부분 " * 2000)
    assert len(body) > config.rag_fulltext_max_chars()
    assert body.index(phrase) > 700
    _insert_document(user_id, "long-context-doc", body)
    assert rag.index_document("long-context-doc", user_id)["index_status"] == "ready"

    hits = rag.search_documents(phrase, user_id)
    assert hits and phrase in hits[0]["text"]
    assert len(hits[0]["text"]) <= config.rag_chunk_max_chars()
    assert len(hits[0]["snippet"]) <= 300

    chat_context = chat_routes.prepare_chat(
        ChatInput(content=phrase, document_ids=["long-context-doc"]),
        {"id": user_id, "memory_enabled": False},
        legacy_search=True,
    )
    assert any(phrase in item["content"] for item in chat_context["document_items"])

    ctx = ToolContext(user_id=user_id)
    search_result = build_registry().get("search_documents").run(ctx, {"query": phrase})
    assert search_result.ok and phrase in json.dumps(search_result.content, ensure_ascii=False)
    read_result = build_registry().get("read_document").run(
        ctx, {"document_id": "long-context-doc", "query": phrase}
    )
    assert read_result.ok and phrase in json.dumps(read_result.content, ensure_ascii=False)


def test_adaptive_vector_k_reaches_owned_chunk_behind_300_other_user_vectors(tmp_path, monkeypatch):
    _require_sqlite_vec()
    owner_id = _setup(tmp_path, monkeypatch)
    other_id = "track-a-other-user"
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (other_id, "other@example.test", "fake-hash", "2026-12-07T00:00:00+00:00"),
        )
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    _insert_document(owner_id, "owner-vector-doc", "owner private material")
    _insert_document(other_id, "other-vector-doc", "other private material")
    with database.get_db() as conn:
        assert rag._load_vector_store(conn, create=True)
        conn.execute(
            "INSERT INTO document_chunks(id,document_id,user_id,ord,page,text,token_count,created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("owner-chunk", "owner-vector-doc", owner_id, 0, None, "owner private material", 3, "2026-12-07"),
        )
        conn.execute(
            "INSERT INTO document_chunk_vectors(embedding,chunk_id) VALUES(?,?)",
            (json.dumps([0.0, 1.0, 0.0]), "owner-chunk"),
        )
        for index in range(300):
            chunk_id = f"other-chunk-{index}"
            conn.execute(
                "INSERT INTO document_chunks(id,document_id,user_id,ord,page,text,token_count,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (chunk_id, "other-vector-doc", other_id, index, None, "other private material", 3, "2026-12-07"),
            )
            conn.execute(
                "INSERT INTO document_chunk_vectors(embedding,chunk_id) VALUES(?,?)",
                (json.dumps([1.0, 0.0, 0.0]), chunk_id),
            )

    monkeypatch.setattr(rag, "embed_texts", lambda texts, *, purpose="query": [[1.0, 0.0, 0.0]])
    # This fixture's target is orthogonal; disable the cutoff only for this adaptive-K test.
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "off")
    hits = rag.search_documents("vector-only-query-phrase", owner_id, top_k=1)
    assert hits and hits[0]["document_id"] == "owner-vector-doc"

    # A stricter explicit distance cutoff is still honored.
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "0.5")
    assert rag.search_documents("vector-only-query-phrase", owner_id, top_k=1) == []


def test_backfill_fills_legacy_chunks_without_vectors(tmp_path, monkeypatch):
    _require_sqlite_vec()
    user_id = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    _insert_document(user_id, "backfill-doc", "legacy chunks need a vector")
    monkeypatch.setattr(rag, "embed_texts", lambda texts, *, purpose="index": None)
    assert rag.index_document("backfill-doc", user_id)["vector_indexed"] is False

    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-embeddings.test/v1")
    monkeypatch.setattr(
        rag,
        "embed_texts",
        lambda texts, *, purpose="index": [[0.1, 0.2, 0.3] for _ in texts],
    )
    assert rag.backfill_missing_vectors(limit=1) == 1
    with database.get_db() as conn:
        assert rag._load_vector_store(conn)
        assert conn.execute("SELECT COUNT(*) FROM document_chunk_vectors").fetchone()[0] == 1


def test_embedding_timeouts_split_and_circuit_breaker_recovers(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "http://fake-embeddings.test/v1")
    monkeypatch.setenv("EMBEDDINGS_BREAKER_FAILURES", "2")
    monkeypatch.setenv("EMBEDDINGS_BREAKER_SECONDS", "60")
    monkeypatch.setenv("EMBEDDINGS_QUERY_TIMEOUT", "3")
    monkeypatch.setenv("EMBEDDINGS_INDEX_TIMEOUT", "20")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    clock = [100.0]
    monkeypatch.setattr(embeddings, "_breaker", embeddings._CircuitBreaker(clock=lambda: clock[0]))
    calls = []

    def fake_post(url, *, headers, json, timeout):
        calls.append(timeout)
        request = httpx.Request("POST", url)
        if len(calls) <= 2:
            return httpx.Response(503, request=request)
        return httpx.Response(
            200,
            json={"data": [{"index": i, "embedding": [0.1, 0.2, 0.3]} for i, _ in enumerate(json["input"])]},
            request=request,
        )

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    assert embeddings.embed_texts(["query"], purpose="query") is None
    assert embeddings.embed_texts(["query"], purpose="query") is None
    assert calls[0].connect == 1 and calls[0].read == 3
    assert embeddings.embed_texts(["query"], purpose="query") is None
    assert len(calls) == 2  # open breaker returns without network I/O

    clock[0] += 61
    assert embeddings.embed_texts(["recovery"], purpose="query") == [[0.1, 0.2, 0.3]]
    assert len(calls) == 3
    assert embeddings.embed_texts(["document"], purpose="index") == [[0.1, 0.2, 0.3]]
    assert calls[3].read == 20
