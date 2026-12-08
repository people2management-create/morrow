"""SQLite connection and versioned schema migration management.

Concurrency notes: the scheduler runs agent work in child processes and the web app
keeps background threads (indexing, verification, push) that write concurrently.
Every connection therefore opts into WAL with a bounded busy timeout, and a COMMIT
that still loses the write lock is retried a few times before it is surfaced.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from app import config

MIGRATIONS_DIR = Path(__file__).with_name("migrations")

logger = logging.getLogger("morrow.database")

_T = TypeVar("_T")

_LOCKED_MESSAGE = re.compile(
    r"database is locked|database table is locked|database schema is locked|database is busy",
    re.IGNORECASE,
)


def is_locked_error(error: BaseException) -> bool:
    """True when SQLite refused a write only because another connection held the lock."""
    if not isinstance(error, sqlite3.OperationalError):
        return False
    return bool(_LOCKED_MESSAGE.search(str(error)))


def apply_pragmas(conn: sqlite3.Connection) -> None:
    """Apply the connection-level settings every writer in this app expects.

    ``journal_mode=WAL`` is persistent for the database file, so it is set on each
    connection only to cover databases created before this change (and to keep
    behaviour identical when the mode cannot be set, such as ``:memory:``).
    """
    if config.sqlite_wal_enabled():
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as exc:  # read-only or locked file: keep going.
            logger.warning("could not enable WAL journal mode: %s", type(exc).__name__)
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(f"PRAGMA busy_timeout = {int(config.sqlite_busy_timeout_ms())}")
    conn.execute("PRAGMA foreign_keys = ON")


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a configured connection; ``timeout`` mirrors the configured busy timeout."""
    busy_seconds = max(0.0, config.sqlite_busy_timeout_ms() / 1000)
    conn = sqlite3.connect(path, timeout=busy_seconds, isolation_level="")
    conn.row_factory = sqlite3.Row
    apply_pragmas(conn)
    return conn


def _commit_with_retry(conn: sqlite3.Connection) -> None:
    """Retry a COMMIT that lost the write lock; SQLite keeps the transaction open."""
    attempts = max(1, int(config.sqlite_commit_retries()))
    delay = max(0.001, config.sqlite_commit_retry_delay_ms() / 1000)
    for attempt in range(1, attempts + 1):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            if not is_locked_error(exc) or attempt == attempts:
                raise
            # A little jitter keeps two workers from retrying in lockstep.
            time.sleep(delay * attempt + random.uniform(0, delay))
            logger.debug("retrying a locked commit (%s/%s)", attempt, attempts)


def retry_locked(
    operation: Callable[[], _T],
    *,
    attempts: int | None = None,
    delay_seconds: float | None = None,
) -> _T:
    """Run ``operation`` again while it fails only because the database is locked.

    Callers must pass an operation that is safe to repeat as a whole, typically one
    that opens its own transaction and has no side effects outside the database.
    """
    total = max(1, int(attempts if attempts is not None else config.sqlite_commit_retries()))
    delay = max(0.001, delay_seconds if delay_seconds is not None else config.sqlite_commit_retry_delay_ms() / 1000)
    for attempt in range(1, total + 1):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_locked_error(exc) or attempt == total:
                raise
            time.sleep(delay * attempt)
    raise AssertionError("unreachable")  # pragma: no cover - loop always returns or raises


@contextmanager
def get_db():
    """Yield a configured connection using the current configured database path."""
    path = Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        yield conn
        _commit_with_retry(conn)
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error:  # the original error matters more than a failed rollback
            pass
        raise
    finally:
        conn.close()


def _database_version(conn: sqlite3.Connection) -> int:
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if not table:
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0])


def _backup_before_migration(path: Path, version: int) -> Path | None:
    """Snapshot an existing, non-empty database before any pending migration."""
    if not path.exists() or path.stat().st_size == 0:
        return None
    backup_dir = path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup_path = backup_dir / f"{path.stem}.pre-migration-v{version:04d}-{timestamp}{path.suffix or '.sqlite3'}"
    with sqlite3.connect(path) as source, sqlite3.connect(backup_path) as destination:
        source.backup(destination)
    if backup_path.name.startswith("agent.pre-migration-v") and backup_path.suffix == ".sqlite3":
        try:
            _prune_premigration_backups(backup_dir, config.premigration_backup_keep())
        except Exception:
            logger.exception("could not prune pre-migration backups; continuing migration")
    return backup_path


def _prune_premigration_backups(backup_dir: Path, keep: int) -> None:
    """Retain the newest agent backups; never touch files outside their exact pattern."""
    if keep <= 0:
        return
    backups = sorted(
        (
            candidate
            for candidate in backup_dir.glob("agent.pre-migration-v*.sqlite3")
            if candidate.is_file() and not candidate.is_symlink()
        ),
        key=lambda candidate: candidate.stat().st_mtime_ns,
    )
    for stale_backup in backups[:-keep]:
        for stale_file in (
            stale_backup,
            Path(f"{stale_backup}-wal"),
            Path(f"{stale_backup}-shm"),
        ):
            try:
                stale_file.unlink(missing_ok=True)
            except OSError:
                logger.exception("could not remove pre-migration backup file %s", stale_file.name)


def _migration_files() -> list[tuple[int, Path]]:
    migrations = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        prefix = path.name.split("_", 1)[0]
        migrations.append((int(prefix), path))
    return migrations


def init_db() -> None:
    """Apply pending migrations, creating a pre-migration backup for existing DBs."""
    path = Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Decide whether a backup is needed before any connection touches the file,
    # because enabling WAL writes a header into a previously empty database.
    has_existing_content = path.exists() and path.stat().st_size > 0
    with connect(path) as conn:
        has_migration_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        applied_versions = (
            {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
            if has_migration_table else set()
        )
        pending_migrations = [
            (version, migration_path)
            for version, migration_path in _migration_files()
            if version not in applied_versions
        ]
        if pending_migrations and has_existing_content:
            _backup_before_migration(path, pending_migrations[0][0])

        for version, migration_path in pending_migrations:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            sql = migration_path.read_text(encoding="utf-8")
            applied_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            safe_name = migration_path.name.replace("'", "''")
            try:
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + sql
                    + "\nINSERT INTO schema_migrations(version,name,applied_at) VALUES("
                    + f"{version},'{safe_name}','{applied_at}');\n"
                    + "COMMIT;"
                )
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
