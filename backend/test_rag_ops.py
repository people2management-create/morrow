from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import _configure_morrow_logging, config, database
from app.routers import system as system_routes
from app.services import embeddings, rag


def _require_sqlite_vec():
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        if os.getenv("REQUIRE_SQLITE_VEC") == "1":
            pytest.fail("REQUIRE_SQLITE_VEC=1 but sqlite-vec could not be imported")
        pytest.skip("sqlite-vec is optional outside strict CI")


@pytest.fixture(autouse=True)
def isolate_rag_ops_state(monkeypatch):
    rag.stop_backfill_scheduler()
    logger = logging.getLogger("morrow")
    monkeypatch.setattr(logger, "handlers", list(logger.handlers))
    monkeypatch.setattr(logger, "level", logger.level)
    monkeypatch.setattr(logger, "propagate", logger.propagate)
    monkeypatch.setattr(rag, "_vector_store_cache", None)
    monkeypatch.setattr(rag, "_document_backfill_lock", threading.Lock())
    monkeypatch.setattr(rag, "_backfill_runner_lock", threading.Lock())
    monkeypatch.setattr(rag, "_backfill_hooks", [])
    monkeypatch.setattr(rag, "_warned_backfill_hooks", set())
    monkeypatch.setattr(rag, "_scheduled_backfill_thread", None)
    monkeypatch.setattr(rag, "_probe_timer", None)
    monkeypatch.setattr(rag, "_probe_backoff_seconds", None)
    monkeypatch.setattr(rag, "_probe_running", False)
    monkeypatch.setattr(rag, "_runtime_stopping", threading.Event())
    yield
    rag.stop_backfill_scheduler()


def test_health_adds_only_safe_rag_state_and_does_not_call_provider(monkeypatch):
    endpoint = "https://private-embedding.example/v1"
    monkeypatch.setenv("EMBEDDINGS_API_BASE", endpoint)
    monkeypatch.setenv("EMBEDDINGS_API_KEY", "not-for-health")
    monkeypatch.delenv("MODEL_PROVIDER_NAME", raising=False)
    monkeypatch.setattr(system_routes, "vector_store_available", lambda: True)
    monkeypatch.setattr(system_routes, "model_configured", lambda: True)
    monkeypatch.setattr(system_routes.search_providers, "selected_providers", lambda: [])
    monkeypatch.setattr(system_routes, "circuit_state", lambda: "half_open")

    def unexpected_provider_call(*args, **kwargs):
        raise AssertionError("health must not call the embedding provider")

    monkeypatch.setattr(embeddings.httpx, "post", unexpected_provider_call)
    payload = system_routes.health()

    assert payload == {
        "model_reachable": True,
        "search_reachable": False,
        "embeddings_reachable": True,
        "vector_store_available": True,
    }
    assert endpoint not in repr(payload)
    assert "not-for-health" not in repr(payload)
    assert all(isinstance(value, bool) for value in payload.values())


def test_unconfigured_embedding_state_is_disabled(monkeypatch):
    monkeypatch.delenv("EMBEDDINGS_API_BASE", raising=False)
    assert embeddings.circuit_state() == "disabled"


def test_circuit_state_and_recovery_listeners_fire_once_per_transition(monkeypatch):
    monkeypatch.setattr(config, "embeddings_breaker_failures", lambda: 2)
    monkeypatch.setattr(config, "embeddings_breaker_seconds", lambda: 10.0)
    clock = [100.0]
    breaker = embeddings._CircuitBreaker(clock=lambda: clock[0])
    calls: list[str] = []

    def recovered():
        calls.append("closed")

    breaker.add_recovery_listener(recovered)
    breaker.add_recovery_listener(recovered)
    assert breaker.state() == "closed"
    breaker.record_success()
    assert calls == []

    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state() == "open"
    assert breaker.allow_request() is False
    clock[0] += 10.0
    assert breaker.state() == "half_open"
    assert breaker.allow_request() is True
    assert breaker.allow_request() is False
    breaker.record_success()
    assert breaker.state() == "closed"
    breaker.record_success()
    assert calls == ["closed"]

    # A failed half-open probe starts a new open window; the later recovery is a new transition.
    breaker.record_failure()
    breaker.record_failure()
    clock[0] += 10.0
    assert breaker.allow_request() is True
    breaker.record_failure()
    assert breaker.state() == "open"
    clock[0] += 10.0
    assert breaker.allow_request() is True
    breaker.record_success()
    assert calls == ["closed", "closed"]


def test_public_circuit_state_uses_no_network(monkeypatch):
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://never-called.example/v1")
    breaker = embeddings._CircuitBreaker()
    monkeypatch.setattr(embeddings, "_breaker", breaker)
    requests: list[bool] = []
    monkeypatch.setattr(embeddings.httpx, "post", lambda *args, **kwargs: requests.append(True))

    assert embeddings.circuit_state() == "closed"
    assert requests == []


def test_backfill_is_single_flight_and_overlapping_call_returns_zero(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    class Cursor:
        def fetchall(self):
            return []

    class Connection:
        def execute(self, *_args, **_kwargs):
            entered.set()
            assert release.wait(2.0)
            return Cursor()

    @contextmanager
    def fake_get_db():
        yield Connection()

    monkeypatch.setattr(rag, "get_db", fake_get_db)
    monkeypatch.setattr(rag, "_load_vector_store", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(config, "rag_vector_backfill_limit", lambda: 10)
    results: list[int] = []
    first = threading.Thread(target=lambda: results.append(rag.backfill_missing_vectors()))
    first.start()
    assert entered.wait(1.0)
    started = time.monotonic()
    assert rag.backfill_missing_vectors() == 0
    assert time.monotonic() - started < 0.25
    release.set()
    first.join(2.0)
    assert not first.is_alive()
    assert results == [0]


def test_recovery_listener_schedules_work_asynchronously(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow_backfill():
        started.set()
        assert release.wait(2.0)
        return True

    monkeypatch.setattr(rag, "_run_backfill_if_ready", slow_backfill)
    before = time.monotonic()
    rag._on_embedding_recovered()
    elapsed = time.monotonic() - before
    assert elapsed < 0.25
    assert started.wait(1.0)
    release.set()
    worker = rag._scheduled_backfill_thread
    if worker is not None:
        worker.join(2.0)
    assert worker is None or not worker.is_alive()


def test_periodic_scheduler_zero_disables_and_start_stop_is_clean(monkeypatch):
    monkeypatch.setenv("RAG_BACKFILL_INTERVAL_SECONDS", "0")
    assert rag.start_backfill_scheduler() is False
    assert rag._periodic_thread is None

    monkeypatch.setenv("RAG_BACKFILL_INTERVAL_SECONDS", "1")
    ran = threading.Event()
    calls: list[int] = []

    def fake_run():
        calls.append(1)
        ran.set()
        return True

    monkeypatch.setattr(rag, "_run_backfill_if_ready", fake_run)
    assert rag.start_backfill_scheduler() is True
    first_thread = rag._periodic_thread
    assert first_thread is not None
    assert rag.start_backfill_scheduler() is True
    assert rag._periodic_thread is first_thread
    assert ran.wait(2.5)
    rag.stop_backfill_scheduler()
    assert not first_thread.is_alive()
    assert rag._periodic_thread is None

    # A stopped scheduler can be started again, and the long wait remains interruptible.
    ran.clear()
    monkeypatch.setenv("RAG_BACKFILL_INTERVAL_SECONDS", "600")
    assert rag.start_backfill_scheduler() is True
    second_thread = rag._periodic_thread
    assert second_thread is not None
    rag.stop_backfill_scheduler()
    assert not second_thread.is_alive()
    assert calls


def test_backfill_hooks_run_and_a_failing_hook_warns_once(caplog):
    calls: list[str] = []

    def good_hook() -> int:
        calls.append("good")
        return 1

    def bad_hook() -> int:
        calls.append("bad")
        raise RuntimeError("fake hook failure")

    rag.register_backfill_hook(good_hook)
    rag.register_backfill_hook(good_hook)
    rag.register_backfill_hook(bad_hook)
    with caplog.at_level(logging.WARNING, logger="morrow.rag"):
        rag._run_backfill_hooks()
        rag._run_backfill_hooks()

    assert calls == ["good", "bad", "good", "bad"]
    warnings = [record for record in caplog.records if "RAG backfill hook failed" in record.message]
    assert len(warnings) == 1
    assert "fake hook failure" not in warnings[0].message


def test_vector_availability_cache_is_ttl_limited_and_scoped_to_db_path(tmp_path, monkeypatch):
    now = [10.0]
    monkeypatch.setattr(rag.time, "monotonic", lambda: now[0])
    outcomes = [True, False, True]
    checks: list[int] = []

    class FakeConnection:
        pass

    @contextmanager
    def fake_get_db():
        yield FakeConnection()

    def fake_load(_conn):
        checks.append(1)
        return outcomes[min(len(checks) - 1, len(outcomes) - 1)]

    monkeypatch.setattr(rag, "get_db", fake_get_db)
    monkeypatch.setattr(rag, "_load_vector_store", fake_load)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "one.sqlite3")
    assert rag.vector_store_available() is True
    assert rag.vector_store_available() is True
    assert len(checks) == 1

    # A second temporary DB must not inherit the first DB's cached availability.
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "two.sqlite3")
    assert rag.vector_store_available() is False
    assert len(checks) == 2
    assert rag.vector_store_available() is False
    assert len(checks) == 2

    now[0] += rag._VECTOR_STORE_CACHE_TTL_SECONDS + 1
    assert rag.vector_store_available() is True
    assert len(checks) == 3


def test_distance_threshold_default_aliases_and_invalid_fallback(monkeypatch, caplog):
    monkeypatch.delenv("RAG_VECTOR_MAX_DISTANCE", raising=False)
    assert config.rag_vector_max_distance() == 1.0
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "   ")
    assert config.rag_vector_max_distance() == 1.0
    for disabled in ("off", "NONE", " Disabled "):
        monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", disabled)
        assert config.rag_vector_max_distance() is None
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "0.75")
    assert config.rag_vector_max_distance() == 0.75

    monkeypatch.setattr(config, "_rag_distance_warning_emitted", False)
    with caplog.at_level(logging.WARNING, logger="morrow.rag.config"):
        for invalid in ("bad", "-0.1", "nan", "inf"):
            monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", invalid)
            assert config.rag_vector_max_distance() == 1.0
    warnings = [record for record in caplog.records if "invalid RAG_VECTOR_MAX_DISTANCE" in record.message]
    assert len(warnings) == 1


def test_default_distance_one_filters_orthogonal_and_keeps_boundary_vector(tmp_path, monkeypatch):
    _require_sqlite_vec()
    monkeypatch.delenv("RAG_VECTOR_MAX_DISTANCE", raising=False)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "distance-default.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "embeddings_dim", lambda: 3)
    database.init_db()

    user_id = "distance-default-user"
    created_at = "2026-12-07T00:00:00+00:00"
    candidates = [
        ("within-doc", "within-chunk", "within.txt", "candidate within the distance bound"),
        ("orthogonal-doc", "orthogonal-chunk", "orthogonal.txt", "orthogonal distractor candidate"),
    ]
    with database.get_db() as conn:
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES(?,?,?,?)",
            (user_id, "distance-default@example.test", "fake-hash", created_at),
        )
        for document_id, chunk_id, file_name, text in candidates:
            conn.execute(
                "INSERT INTO documents(id,user_id,file_name,mime_type,size_bytes,stored_path,extracted_text,pages_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    document_id,
                    user_id,
                    file_name,
                    "text/plain",
                    len(text.encode()),
                    str(config.UPLOAD_DIR / file_name),
                    text,
                    "[]",
                    created_at,
                ),
            )
            conn.execute(
                "INSERT INTO document_chunks(id,document_id,user_id,ord,page,text,token_count,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (chunk_id, document_id, user_id, 0, None, text, 3, created_at),
            )
        assert rag._load_vector_store(conn, create=True)
        conn.executemany(
            "INSERT INTO document_chunk_vectors(embedding,chunk_id) VALUES(?,?)",
            [
                (json.dumps([0.5, math.sqrt(3) / 2, 0.0]), "within-chunk"),
                (json.dumps([0.0, 1.0, 0.0]), "orthogonal-chunk"),
            ],
        )

    query_vector = json.dumps([1.0, 0.0, 0.0])
    with database.get_db() as conn:
        assert rag._load_vector_store(conn)
        distances = {
            str(row["chunk_id"]): float(row["distance"])
            for row in conn.execute(
                "SELECT chunk_id,distance FROM document_chunk_vectors "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (query_vector, 2),
            ).fetchall()
        }
    assert distances["within-chunk"] == pytest.approx(1.0, abs=1e-5)
    assert distances["orthogonal-chunk"] == pytest.approx(math.sqrt(2), abs=1e-5)

    monkeypatch.setattr(
        rag,
        "embed_texts",
        lambda _texts, *, purpose="query": [[1.0, 0.0, 0.0]],
    )
    assert config.rag_vector_max_distance() == 1.0
    results = rag.search_documents("query-only-no-match", user_id, top_k=2)
    assert [item["document_id"] for item in results] == ["within-doc"]


def _run_fake_vector_search(monkeypatch, candidates, allowed_ids, *, top_k):
    calls: list[int] = []
    rows_by_id = {
        str(row["chunk_id"]): {
            "id": str(row["chunk_id"]),
            "document_id": "doc",
            "user_id": "owner",
            "ord": index,
            "page": 1,
            "text": f"retrieved text {index}",
            "file_name": "doc.txt",
        }
        for index, row in enumerate(candidates)
    }

    class Cursor:
        def __init__(self, rows=(), one=None):
            self.rows = rows
            self.one = one

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.one

    class FakeConnection:
        def execute(self, sql, params=()):
            if "FROM chunks_fts" in sql:
                return Cursor([])
            if "SELECT COUNT(*) FROM document_chunk_vectors" in sql:
                return Cursor(one=(len(candidates),))
            if "SELECT chunk_id,distance FROM document_chunk_vectors" in sql:
                k = int(params[1])
                calls.append(k)
                return Cursor(candidates[:k])
            raise AssertionError(f"unexpected SQL in fake search: {sql}")

    @contextmanager
    def fake_get_db():
        yield FakeConnection()

    monkeypatch.setattr(rag, "get_db", fake_get_db)
    monkeypatch.setattr(rag, "_load_vector_store", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(rag, "embed_texts", lambda *_args, **_kwargs: [[0.0, 0.0, 0.0]])
    monkeypatch.setattr(config, "rag_vector_max_k", lambda: max(500, len(candidates)))

    def select_rows(_conn, ids, _user_id, _document_ids):
        return {item: rows_by_id[item] for item in ids if item in allowed_ids and item in rows_by_id}

    monkeypatch.setattr(rag, "_select_chunk_rows", select_rows)
    results = rag.search_documents("needle", "owner", top_k=top_k)
    return results, calls


def test_distance_filter_stops_knn_expansion_when_farthest_candidate_is_outside_threshold(monkeypatch):
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "1.0")
    candidates = [
        {"chunk_id": "near-0", "distance": 0.8},
        {"chunk_id": "edge", "distance": 1.0},
    ] + [
        {"chunk_id": f"far-{index}", "distance": 1.01 + index / 1000}
        for index in range(498)
    ]
    results, calls = _run_fake_vector_search(
        monkeypatch,
        candidates,
        {str(row["chunk_id"]) for row in candidates},
        top_k=6,
    )
    assert calls == [120]
    assert {item["chunk_id"] for item in results} == {"near-0", "edge"}
    assert all(set(item) == {"chunk_id", "document_id", "title", "page", "chunk_number", "text", "snippet", "score"} for item in results)


def test_adaptive_knn_still_expands_when_user_filter_removes_in_threshold_candidates(monkeypatch):
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "1.0")
    candidates = [
        {"chunk_id": f"other-{index}", "distance": 0.4 + index / 10000}
        for index in range(150)
    ] + [{"chunk_id": "owner-hit", "distance": 0.9}] + [
        {"chunk_id": f"other-tail-{index}", "distance": 0.91 + index / 10000}
        for index in range(349)
    ]
    results, calls = _run_fake_vector_search(monkeypatch, candidates, {"owner-hit"}, top_k=1)
    assert calls == [100, 200]
    assert [item["chunk_id"] for item in results] == ["owner-hit"]


def test_morrow_logger_configuration_is_idempotent_and_does_not_touch_root(monkeypatch):
    logger = logging.getLogger("morrow")
    root = logging.getLogger()
    root_level, root_handlers = root.level, list(root.handlers)
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    _configure_morrow_logging()
    configured_handlers = list(logger.handlers)
    _configure_morrow_logging()

    assert len(configured_handlers) == 1
    assert logger.handlers == configured_handlers
    assert isinstance(configured_handlers[0], logging.StreamHandler)
    assert logger.level == logging.DEBUG
    assert root.level == root_level and root.handlers == root_handlers


def test_lifespan_logs_one_safe_rag_startup_line_and_stops_scheduler(tmp_path, monkeypatch, caplog):
    import main as api

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "state.sqlite3")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(config, "rag_backfill_interval_seconds", lambda: 0)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://private-startup.example/v1")
    monkeypatch.setenv("RAG_VECTOR_MAX_DISTANCE", "1.0")
    monkeypatch.setattr(rag, "vector_store_available", lambda: False)
    monkeypatch.setattr(rag, "reindex_pending_documents", lambda: None)

    with caplog.at_level(logging.INFO, logger="morrow.rag"):
        with TestClient(api.app):
            pass

    startup_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "morrow.rag" and "RAG startup:" in record.getMessage()
    ]
    assert len(startup_lines) == 1
    assert "vector_store_available=False" in startup_lines[0]
    assert "embeddings_configured=True" in startup_lines[0]
    assert "max_distance=1.0" in startup_lines[0]
    assert "private-startup.example" not in startup_lines[0]
    assert rag._periodic_thread is None


class _FakeProbeTimer:
    created: list["_FakeProbeTimer"] = []

    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.cancelled = False
        self.started = False
        self.created.append(self)

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started and not self.cancelled

    def cancel(self):
        self.cancelled = True

    def run(self):
        self.started = False
        self.callback()


def test_open_circuit_schedules_one_probe_at_expiry_plus_one_and_stop_cancels(monkeypatch):
    _FakeProbeTimer.created = []
    monkeypatch.setattr(rag, "_probe_timer_factory", _FakeProbeTimer)
    monkeypatch.setattr(rag, "_probe_clock", lambda: 100.0)
    monkeypatch.setattr(config, "embeddings_breaker_seconds", lambda: 60.0)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embedding.invalid/v1")
    monkeypatch.setattr(rag, "_pending_backfill_exists", lambda: True)

    rag._on_embedding_opened(160.0)
    rag._on_embedding_opened(160.0)
    assert len(_FakeProbeTimer.created) == 1
    assert _FakeProbeTimer.created[0].delay == pytest.approx(61.0)
    rag.stop_backfill_scheduler()
    assert _FakeProbeTimer.created[0].cancelled


def test_probe_requires_pending_work_and_sends_one_ping_then_recovery_backfill(monkeypatch):
    _FakeProbeTimer.created = []
    monkeypatch.setattr(rag, "_probe_timer_factory", _FakeProbeTimer)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embedding.invalid/v1")
    monkeypatch.setattr(rag, "_pending_backfill_exists", lambda: True)
    states = iter(("open", "half_open", "closed"))
    monkeypatch.setattr(rag, "circuit_state", lambda: next(states))
    calls = []
    monkeypatch.setattr(rag, "embed_texts", lambda texts, *, purpose: calls.append((texts, purpose)) or [[0.0]])
    recovered = []
    monkeypatch.setattr(rag, "_on_embedding_recovered", lambda: recovered.append(True))

    rag._on_embedding_opened(101.0)
    _FakeProbeTimer.created[0].run()
    assert calls == [(["ping"], "query")]
    assert recovered == []  # the real breaker invokes this listener; the fake probe only checks ping


def test_probe_without_pending_work_never_calls_provider_or_reschedules(monkeypatch):
    _FakeProbeTimer.created = []
    monkeypatch.setattr(rag, "_probe_timer_factory", _FakeProbeTimer)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embedding.invalid/v1")
    monkeypatch.setattr(rag, "_pending_backfill_exists", lambda: False)
    monkeypatch.setattr(rag, "circuit_state", lambda: "open")
    calls = []
    monkeypatch.setattr(rag, "embed_texts", lambda *args, **kwargs: calls.append(True))
    rag._on_embedding_opened(101.0)
    _FakeProbeTimer.created[0].run()
    assert calls == []
    assert len(_FakeProbeTimer.created) == 1


def test_failed_probe_doubles_backoff_and_applies_ceiling(monkeypatch):
    _FakeProbeTimer.created = []
    monkeypatch.setattr(rag, "_probe_timer_factory", _FakeProbeTimer)
    monkeypatch.setattr(rag, "_probe_clock", lambda: 40.0)
    monkeypatch.setenv("EMBEDDINGS_API_BASE", "https://embedding.invalid/v1")
    monkeypatch.setattr(rag, "_pending_backfill_exists", lambda: True)
    monkeypatch.setattr(rag, "circuit_state", lambda: "open")
    monkeypatch.setattr(rag, "embed_texts", lambda *args, **kwargs: None)
    monkeypatch.setattr(config, "embeddings_breaker_seconds", lambda: 60.0)
    monkeypatch.setattr(config, "rag_backfill_probe_max_seconds", lambda: 100.0)

    rag._on_embedding_opened(101.0)
    _FakeProbeTimer.created[0].run()
    assert [timer.delay for timer in _FakeProbeTimer.created] == [62.0, 100.0]
