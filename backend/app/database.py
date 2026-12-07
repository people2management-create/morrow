"""SQLite connection and versioned schema migration management."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app import config

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


@contextmanager
def get_db():
    """Yield a configured connection using the current configured database path."""
    path = Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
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
    return backup_path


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
    with sqlite3.connect(path, timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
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
        if pending_migrations:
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
