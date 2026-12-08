from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import config, database
from app.database import init_db


FIXTURE_PATH = Path(__file__).parent / "test_support" / "legacy_schema_v0.sql"
LEGACY_TABLES = (
    "users",
    "sessions",
    "conversations",
    "messages",
    "documents",
    "memories",
    "integrations",
    "google_oauth_states",
    "google_tokens",
    "generated_images",
    "calendar_events",
    "approvals",
    "audit_log",
)


def _create_legacy_database(database_path: Path) -> None:
    """Create the fixed pre-versioning schema with synthetic rows only."""
    with sqlite3.connect(database_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(FIXTURE_PATH.read_text(encoding="utf-8"))
        conn.executescript(
            """
            INSERT INTO users VALUES
                ('legacy-user', 'legacy@example.test', 'synthetic-password-hash', 1, '2025-01-01T00:00:00Z');
            INSERT INTO sessions VALUES
                ('synthetic-session-hash', 'legacy-user', '2030-01-01T00:00:00Z', '2025-01-01T00:00:00Z');
            INSERT INTO conversations VALUES
                ('legacy-conversation', 'legacy-user', '합성 레거시 대화', '2025-01-01T00:00:00Z', '2025-01-01T00:01:00Z');
            INSERT INTO messages VALUES
                ('legacy-message', 'legacy-conversation', 'user', 'messagesearchtoken legacy message', '[]', 'completed', '2025-01-01T00:01:00Z');
            INSERT INTO documents VALUES
                ('legacy-document', 'legacy-user', 'legacy-conversation', 'synthetic.txt', 'text/plain', 29,
                 '/synthetic/legacy.txt', 'synthetic document content', '[]', '2025-01-01T00:02:00Z');
            INSERT INTO memories VALUES
                ('legacy-memory', 'legacy-user', 'memorysearchtoken legacy memory', '사용자 직접 추가',
                 '2025-01-01T00:03:00Z', '2025-01-01T00:03:00Z');
            INSERT INTO integrations VALUES
                ('legacy-user', 'synthetic-provider', 0, '[]', '2025-01-01T00:04:00Z');
            INSERT INTO google_oauth_states VALUES
                ('synthetic-state-hash', 'legacy-user', 'synthetic-code-verifier',
                 '2030-01-01T00:00:00Z', '2025-01-01T00:05:00Z');
            INSERT INTO google_tokens VALUES
                ('legacy-user', 'synthetic-encrypted-token', '2030-01-01T00:00:00Z', '2025-01-01T00:06:00Z');
            INSERT INTO generated_images VALUES
                ('legacy-image', 'legacy-user', 'synthetic image prompt', '/synthetic/image.png', '2025-01-01T00:07:00Z');
            INSERT INTO calendar_events VALUES
                ('legacy-event', 'legacy-user', '합성 일정', '2025-01-02T09:00:00Z', '2025-01-02T10:00:00Z',
                 'synthetic note', '2025-01-01T00:08:00Z');
            INSERT INTO approvals VALUES
                ('legacy-approval', 'legacy-user', 'synthetic.action', '{"value":"synthetic"}', 'pending', '{}',
                 'legacy-idempotency-key', '2025-01-01T00:09:00Z', '2025-01-01T00:09:00Z');
            INSERT INTO audit_log VALUES
                ('legacy-audit', 'legacy-user', 'synthetic.action', '{"source":"fixture"}', '2025-01-01T00:10:00Z');
            """
        )


def _snapshot_legacy_rows(conn: sqlite3.Connection) -> dict[str, tuple[tuple[str, ...], list[tuple[object, ...]]]]:
    """Capture every column and row in the 13 pre-versioned application tables."""
    snapshot: dict[str, tuple[tuple[str, ...], list[tuple[object, ...]]]] = {}
    for table in LEGACY_TABLES:
        columns = tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{table}")'))
        quoted_columns = ", ".join(f'"{column}"' for column in columns)
        rows = [tuple(row) for row in conn.execute(f'SELECT {quoted_columns} FROM "{table}" ORDER BY rowid')]
        snapshot[table] = (columns, rows)
    return snapshot


def _assert_legacy_rows_preserved(
    conn: sqlite3.Connection,
    snapshot: dict[str, tuple[tuple[str, ...], list[tuple[object, ...]]]],
) -> None:
    for table, (columns, expected_rows) in snapshot.items():
        quoted_columns = ", ".join(f'"{column}"' for column in columns)
        actual_rows = [tuple(row) for row in conn.execute(f'SELECT {quoted_columns} FROM "{table}" ORDER BY rowid')]
        assert actual_rows == expected_rows, f"legacy rows changed in {table}"


def _assert_fts_searches(conn: sqlite3.Connection) -> None:
    memory_hits = [tuple(row) for row in conn.execute(
        "SELECT memory_id FROM memories_fts WHERE memories_fts MATCH ?", ("memorysearchtoken",)
    )]
    assert memory_hits == [("legacy-memory",)]
    message_hits = [tuple(row) for row in conn.execute(
        "SELECT message_id FROM messages_fts WHERE messages_fts MATCH ?", ("messagesearchtoken",)
    )]
    assert message_hits == [("legacy-message",)]

    conn.execute(
        "INSERT INTO document_chunks(id, document_id, user_id, ord, page, text, token_count, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy-chunk",
            "legacy-document",
            "legacy-user",
            0,
            1,
            "chunksearchtoken synthetic indexed chunk",
            3,
            "2025-01-01T00:11:00Z",
        ),
    )
    chunk_hits = [tuple(row) for row in conn.execute(
        "SELECT chunk_id FROM chunks_fts WHERE chunks_fts MATCH ?", ("chunksearchtoken",)
    )]
    assert chunk_hits == [("legacy-chunk",)]


def _latest_migration_version() -> int:
    return max(version for version, _ in database._migration_files())


def _backup_files(database_path: Path) -> list[Path]:
    return sorted((database_path.parent / "backups").glob("agent.pre-migration-v*.sqlite3"))


def test_full_legacy_schema_migrates_and_preserves_all_rows_and_pre_migration_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "agent.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    _create_legacy_database(database_path)

    with sqlite3.connect(database_path) as conn:
        before = _snapshot_legacy_rows(conn)
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None
        existing_tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        assert existing_tables == set(LEGACY_TABLES)

    init_db()
    backups = _backup_files(database_path)
    assert len(backups) == 1
    assert "agent.pre-migration-v0001-" in backups[0].name
    with sqlite3.connect(backups[0]) as backup:
        _assert_legacy_rows_preserved(backup, before)
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert backup.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None

    migration_files = database._migration_files()
    migration_versions = [version for version, _ in migration_files]
    with database.connect(database_path) as migrated:
        _assert_legacy_rows_preserved(migrated, before)
        assert tuple(migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone()) == (
            max(migration_versions),
        )
        recorded_versions = [
            tuple(row) for row in migrated.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        assert recorded_versions == [
            (version,) for version in migration_versions
        ]
        _assert_fts_searches(migrated)
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []

    backup_count = len(_backup_files(database_path))
    init_db()
    assert len(_backup_files(database_path)) == backup_count == 1
    with database.connect(database_path) as migrated:
        _assert_legacy_rows_preserved(migrated, before)
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("through_version", [1, 10])
def test_full_legacy_schema_resumes_from_intermediate_migration_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, through_version: int
) -> None:
    database_path = tmp_path / "agent.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    _create_legacy_database(database_path)

    all_migrations = database._migration_files()
    partial_migrations = [
        (version, path) for version, path in all_migrations if version <= through_version
    ]
    assert partial_migrations
    with monkeypatch.context() as patch:
        patch.setattr(database, "_migration_files", lambda: partial_migrations)
        init_db()

    with database.connect(database_path) as partially_migrated:
        intermediate_snapshot = _snapshot_legacy_rows(partially_migrated)
        assert tuple(partially_migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone()) == (
            through_version,
        )
        recorded_versions = [
            tuple(row)
            for row in partially_migrated.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        assert recorded_versions == [
            (version,) for version, _ in partial_migrations
        ]

    backup_count = len(_backup_files(database_path))
    assert backup_count == 1
    init_db()
    init_db()
    assert len(_backup_files(database_path)) == backup_count + 1

    with database.connect(database_path) as migrated:
        _assert_legacy_rows_preserved(migrated, intermediate_snapshot)
        assert tuple(migrated.execute("SELECT MAX(version) FROM schema_migrations").fetchone()) == (
            _latest_migration_version(),
        )
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
        _assert_fts_searches(migrated)
