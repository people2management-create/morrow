"""SQLite WAL, busy-timeout, and write-lock retry behaviour."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app import config, database
from app.database import get_db, init_db, is_locked_error, retry_locked


def _prepare(tmp_path, monkeypatch):
    path = tmp_path / "concurrency.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", path)
    init_db()
    with get_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT NOT NULL)")
    return path


def test_connections_use_wal_normal_sync_and_configured_busy_timeout(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    monkeypatch.setenv("SQLITE_BUSY_TIMEOUT_MS", "1234")

    with get_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234

    monkeypatch.setenv("SQLITE_BUSY_TIMEOUT_MS", "not-a-number")
    assert config.sqlite_busy_timeout_ms() == 5000
    monkeypatch.setenv("SQLITE_BUSY_TIMEOUT_MS", "999999")
    assert config.sqlite_busy_timeout_ms() == 60000


def test_wal_can_be_turned_off_by_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_WAL_ENABLED", "0")
    path = tmp_path / "no-wal.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", path)
    init_db()
    with get_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"


def test_concurrent_writers_are_serialized_without_locked_errors(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    monkeypatch.setenv("SQLITE_BUSY_TIMEOUT_MS", "5000")
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def writer(number: int) -> None:
        barrier.wait()
        for index in range(5):
            try:
                with get_db() as conn:
                    conn.execute("INSERT INTO notes(value) VALUES(?)", (f"{number}-{index}",))
            except BaseException as exc:  # surfaced below
                errors.append(exc)
                return

    threads = [threading.Thread(target=writer, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 20


def test_writer_waits_for_a_held_write_transaction(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    monkeypatch.setenv("SQLITE_BUSY_TIMEOUT_MS", "5000")
    started = threading.Event()
    finished = threading.Event()
    errors: list[BaseException] = []

    with get_db() as holder:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO notes(value) VALUES('holder')")
        started.set()

        def contender() -> None:
            try:
                with get_db() as conn:
                    conn.execute("INSERT INTO notes(value) VALUES('contender')")
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=contender)
        thread.start()
        assert started.wait(5)
        time.sleep(0.2)
        assert not finished.is_set()  # the contender is waiting on the write lock

    thread.join(timeout=15)
    assert errors == []
    assert finished.is_set()
    with get_db() as conn:
        values = {row[0] for row in conn.execute("SELECT value FROM notes").fetchall()}
    assert values == {"holder", "contender"}


class _FlakyCommit:
    def __init__(self, failures: int, message: str = "database is locked") -> None:
        self.failures = failures
        self.message = message
        self.attempts = 0

    def commit(self) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise sqlite3.OperationalError(self.message)


def test_locked_commit_is_retried_and_other_errors_surface(monkeypatch):
    monkeypatch.setenv("SQLITE_COMMIT_RETRIES", "3")
    monkeypatch.setenv("SQLITE_COMMIT_RETRY_DELAY_MS", "1")

    flaky = _FlakyCommit(failures=2)
    database._commit_with_retry(flaky)
    assert flaky.attempts == 3

    broken = _FlakyCommit(failures=5)
    with pytest.raises(sqlite3.OperationalError):
        database._commit_with_retry(broken)
    assert broken.attempts == 3

    other = _FlakyCommit(failures=1, message="no such table: notes")
    with pytest.raises(sqlite3.OperationalError):
        database._commit_with_retry(other)
    assert other.attempts == 1


def test_retry_locked_repeats_only_lock_errors(monkeypatch):
    monkeypatch.setenv("SQLITE_COMMIT_RETRY_DELAY_MS", "1")
    attempts = {"count": 0}

    def operation() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "done"

    assert retry_locked(operation, attempts=5) == "done"
    assert attempts["count"] == 3

    def fatal() -> None:
        raise sqlite3.OperationalError("no such column: missing")

    with pytest.raises(sqlite3.OperationalError):
        retry_locked(fatal, attempts=5)

    assert is_locked_error(sqlite3.OperationalError("database is locked")) is True
    assert is_locked_error(sqlite3.OperationalError("no such table: x")) is False
    assert is_locked_error(RuntimeError("database is locked")) is False


def test_schema_migrations_are_recorded_once_with_the_new_preflight_version(tmp_path, monkeypatch):
    path = tmp_path / "migrations.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", path)
    init_db()
    init_db()
    with get_db() as conn:
        versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        columns = {row[1] for row in conn.execute("PRAGMA table_info(schedules)").fetchall()}
    assert versions == [version for version, _ in database._migration_files()]
    assert {"preflight_json", "preflight_state_json", "last_preflight_at"} <= columns
