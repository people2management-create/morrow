from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import backup_db


def _create_wal_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    connection.commit()
    return connection


def test_online_backup_includes_committed_wal_data_while_writer_is_open(tmp_path):
    database_path = tmp_path / "agent.sqlite3"
    writer = _create_wal_database(database_path)
    try:
        writer.execute("INSERT INTO records(value) VALUES (?)", ("latest row",))
        writer.commit()
        assert Path(f"{database_path}-wal").exists()

        result = backup_db.create_daily_backup(database_path, tmp_path / "daily")

        snapshot_path = tmp_path / "daily" / result.filename
        with closing(sqlite3.connect(snapshot_path)) as snapshot:
            assert snapshot.execute("SELECT value FROM records").fetchall() == [("latest row",)]
            assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert writer.execute("SELECT value FROM records").fetchall() == [("latest row",)]
        assert result.size_bytes == snapshot_path.stat().st_size
    finally:
        writer.close()


def test_failed_integrity_check_removes_incomplete_backup(tmp_path, monkeypatch):
    database_path = tmp_path / "agent.sqlite3"
    with closing(_create_wal_database(database_path)):
        pass
    out_dir = tmp_path / "daily"
    monkeypatch.setattr(backup_db, "_integrity_check", lambda _path: False)

    with pytest.raises(backup_db.BackupError, match="integrity_check"):
        backup_db.create_daily_backup(database_path, out_dir)

    assert list(out_dir.iterdir()) == []


def test_retention_prunes_only_old_daily_backups_and_matching_files(tmp_path):
    database_path = tmp_path / "agent.sqlite3"
    with closing(_create_wal_database(database_path)):
        pass
    out_dir = tmp_path / "daily"
    out_dir.mkdir()
    old_daily = out_dir / "agent.daily-20260101T000000.000000Z.sqlite3"
    old_daily.write_bytes(b"old daily snapshot")
    old_files = out_dir / "agent.daily-20260101T000000.000000Z.files"
    old_files.mkdir()
    (old_files / "uploads").mkdir()
    (old_files / "uploads" / "old.txt").write_text("old", encoding="utf-8")
    premigration = out_dir / "agent.pre-migration-v0023-20260101T000000Z.sqlite3"
    premigration.write_bytes(b"keep migration backup")
    unrelated = out_dir / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")
    old_time = 1_700_000_000
    os.utime(old_daily, (old_time, old_time))

    result = backup_db.create_daily_backup(
        database_path,
        out_dir,
        keep=1,
        now=datetime(2026, 12, 8, tzinfo=timezone.utc),
    )

    assert not old_daily.exists()
    assert not old_files.exists()
    assert premigration.read_bytes() == b"keep migration backup"
    assert unrelated.read_text(encoding="utf-8") == "keep"
    assert result.removed_backups == (old_daily.name,)
    assert [path.name for path in out_dir.glob("agent.daily-*.sqlite3")] == [result.filename]


@pytest.mark.parametrize("keep", [0, -2])
def test_nonpositive_keep_disables_daily_cleanup(tmp_path, keep):
    database_path = tmp_path / "agent.sqlite3"
    with closing(_create_wal_database(database_path)):
        pass
    out_dir = tmp_path / "daily"
    out_dir.mkdir()
    old_daily = out_dir / "agent.daily-old.sqlite3"
    old_daily.write_bytes(b"retain")

    result = backup_db.create_daily_backup(database_path, out_dir, keep=keep)

    assert old_daily.read_bytes() == b"retain"
    assert result.removed_backups == ()
    assert len(list(out_dir.glob("agent.daily-*.sqlite3"))) == 2


def test_include_files_copies_uploads_and_generated_images_to_timestamp_directory(tmp_path):
    database_path = tmp_path / "agent.sqlite3"
    with closing(_create_wal_database(database_path)):
        pass
    uploads = tmp_path / "uploads"
    generated = tmp_path / "generated"
    uploads.mkdir()
    generated.mkdir()
    (uploads / "document.bin").write_bytes(b"upload")
    (generated / "picture.png").write_bytes(b"image")
    out_dir = tmp_path / "daily"

    result = backup_db.create_daily_backup(
        database_path,
        out_dir,
        include_files=True,
        upload_dir=uploads,
        generated_dir=generated,
    )

    assert result.files_directory == result.filename.removesuffix(".sqlite3") + ".files"
    files_dir = out_dir / result.files_directory
    assert (files_dir / "uploads" / "document.bin").read_bytes() == b"upload"
    assert (files_dir / "generated" / "picture.png").read_bytes() == b"image"


def test_dry_run_does_not_create_output_or_print_local_paths(tmp_path, capsys):
    database_path = tmp_path / "agent.sqlite3"
    with closing(_create_wal_database(database_path)):
        pass
    out_dir = tmp_path / "not-created" / "daily"

    exit_code = backup_db.main([
        "--db",
        str(database_path),
        "--out-dir",
        str(out_dir),
        "--dry-run",
    ])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert not out_dir.exists()
    assert str(tmp_path) not in output
    assert "agent.daily-" in output
    assert "미리 보기" in output
