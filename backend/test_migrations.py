import sqlite3

from app import config
from app.database import init_db


def test_new_database_gets_one_versioned_migration_without_empty_backup(tmp_path, monkeypatch):
    database_path = tmp_path / "fresh.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)

    init_db()
    init_db()

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall() == [
            (1, "0001_initial_schema.sql"),
            (2, "0002_tool_calls.sql"),
        ]
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone() == ("users",)
    assert not (tmp_path / "backups").exists()


def test_legacy_database_is_backed_up_before_migration_and_data_is_preserved(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, "
            "password_hash TEXT NOT NULL, memory_enabled INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
            ("existing-user", "legacy@example.test", "hash", 1, "2025-01-01T00:00:00+00:00"),
        )

    init_db()
    v1_backups = list((tmp_path / "backups").glob("legacy.pre-migration-v0001-*.sqlite3"))
    v2_backups = list((tmp_path / "backups").glob("legacy.pre-migration-v0002-*.sqlite3"))
    assert len(v1_backups) == 1 and v2_backups == []
    with sqlite3.connect(v1_backups[0]) as backup:
        assert backup.execute(
            "SELECT id, email FROM users WHERE id='existing-user'"
        ).fetchone() == ("existing-user", "legacy@example.test")
        assert backup.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None

    with sqlite3.connect(database_path) as migrated:
        assert migrated.execute(
            "SELECT id, email FROM users WHERE id='existing-user'"
        ).fetchone() == ("existing-user", "legacy@example.test")
        assert migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (2,)
        assert migrated.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_calls'").fetchone() == (1,)

    init_db()
    assert len(list((tmp_path / "backups").glob("legacy.pre-migration-v0001-*.sqlite3"))) == 1
    assert list((tmp_path / "backups").glob("legacy.pre-migration-v0002-*.sqlite3")) == []
