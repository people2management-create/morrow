import sqlite3

from app import config
from app import database
from app.database import init_db


def _migration_rows():
    return [(version, path.name) for version, path in database._migration_files()]


def _latest_migration_version():
    return max(version for version, _ in database._migration_files())


def test_new_database_gets_one_versioned_migration_without_empty_backup(tmp_path, monkeypatch):
    database_path = tmp_path / "fresh.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)

    init_db()
    init_db()

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall() == _migration_rows()
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone() == ("users",)
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
        ).fetchone() == ("chunks_fts",)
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
        assert migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (_latest_migration_version(),)
        assert migrated.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_calls'").fetchone() == (1,)
        assert migrated.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_chunks'").fetchone() == (1,)

    init_db()
    assert len(list((tmp_path / "backups").glob("legacy.pre-migration-v0001-*.sqlite3"))) == 1
    assert list((tmp_path / "backups").glob("legacy.pre-migration-v0002-*.sqlite3")) == []


def test_v2_database_upgrade_preserves_existing_documents_and_fts_tracks_chunk_lifecycle(tmp_path, monkeypatch):
    database_path = tmp_path / "version-two.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        for migration in ("0001_initial_schema.sql", "0002_tool_calls.sql"):
            conn.executescript((config.APP_DIR / "app" / "migrations" / migration).read_text(encoding="utf-8"))
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO schema_migrations VALUES(?,?,?)",
            [(1, "0001_initial_schema.sql", "2026-01-01"), (2, "0002_tool_calls.sql", "2026-01-01")],
        )
        conn.execute(
            "INSERT INTO users(id,email,password_hash,created_at) VALUES('u','u@example.test','hash','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO documents(id,user_id,file_name,mime_type,size_bytes,stored_path,extracted_text,pages_json,created_at) "
            "VALUES('d','u','legacy.txt','text/plain',1,'/tmp/legacy.txt','legacy body','[]','2026-01-01')"
        )

    init_db()
    init_db()

    backups = list((tmp_path / "backups").glob("version-two.pre-migration-v0003-*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT id,file_name,extracted_text FROM documents").fetchone() == (
            "d", "legacy.txt", "legacy body"
        )
        assert "index_status" not in {row[1] for row in backup.execute("PRAGMA table_info(documents)")}

    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("SELECT id,file_name,extracted_text,index_status FROM documents").fetchone() == (
            "d", "legacy.txt", "legacy body", "pending"
        )
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (_latest_migration_version(),)
        conn.execute(
            "INSERT INTO document_chunks(id,document_id,user_id,ord,page,text,token_count,created_at) "
            "VALUES('c','d','u',0,3,'unique legacy phrase',3,'2026-01-01')"
        )
        assert conn.execute("SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH 'legacy'").fetchall() == [("c",)]
        conn.execute("DELETE FROM documents WHERE id='d'")
        assert conn.execute("SELECT COUNT(*) FROM document_chunks").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone() == (0,)


def test_migration_runner_applies_missing_version_below_an_already_recorded_version(tmp_path, monkeypatch):
    database_path = tmp_path / "version-gap.sqlite3"
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0004_gap_repair.sql").write_text(
        "CREATE TABLE gap_repair (value TEXT NOT NULL); INSERT INTO gap_repair VALUES ('applied');",
        encoding="utf-8",
    )
    (migrations_dir / "0005_already_applied.sql").write_text(
        "CREATE TABLE should_not_repeat (value TEXT);",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "DB_PATH", database_path)
    monkeypatch.setattr(database, "MIGRATIONS_DIR", migrations_dir)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO schema_migrations VALUES(?,?,?)",
            [(3, "0003_previous.sql", "2026-01-01"), (5, "0005_already_applied.sql", "2026-01-01")],
        )

    init_db()

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("SELECT value FROM gap_repair").fetchall() == [("applied",)]
        assert conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall() == [
            (3,), (4,), (5,)
        ]
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='should_not_repeat'"
        ).fetchone() is None
    assert len(list((tmp_path / "backups").glob("version-gap.pre-migration-v0004-*.sqlite3"))) == 1
