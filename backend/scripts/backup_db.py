#!/usr/bin/env python3
"""Create verified daily SQLite backups without stopping the application.

Run from ``backend/``::

    python scripts/backup_db.py
    python scripts/backup_db.py --keep 14 --include-files
    python scripts/backup_db.py --dry-run

The database is copied with SQLite's online backup API, so committed WAL data
is included. Optional upload and generated-image copies are stored in a
same-timestamp ``agent.daily-*.files`` directory beside the database snapshot.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

_BACKEND_DIR = Path(__file__).resolve().parents[1]


class BackupError(RuntimeError):
    """A backup operation failed without exposing local paths or data."""


@dataclass(frozen=True)
class BackupResult:
    filename: str
    size_bytes: int | None
    files_directory: str | None
    removed_backups: tuple[str, ...]
    dry_run: bool = False


def _default_db_path() -> Path:
    return Path(os.getenv("DATABASE_PATH", str(_BACKEND_DIR / "data" / "agent.sqlite3"))).expanduser()


def _default_upload_dir() -> Path:
    return Path(os.getenv("UPLOAD_DIR", str(_BACKEND_DIR / "data" / "uploads"))).expanduser()


def _default_generated_dir() -> Path:
    return Path(
        os.getenv("GENERATED_IMAGE_DIR", str(_BACKEND_DIR / "data" / "generated"))
    ).expanduser()


def _timestamp(now: datetime | None = None) -> str:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _daily_backups(out_dir: Path) -> list[Path]:
    if not out_dir.exists():
        return []
    try:
        return [path for path in out_dir.glob("agent.daily-*.sqlite3") if path.is_file()]
    except OSError:
        raise BackupError("일일 백업 목록을 읽지 못했습니다") from None


def _planned_removals(out_dir: Path, keep: int, new_filename: str) -> tuple[str, ...]:
    if keep <= 0:
        return ()
    candidates: list[tuple[int, str, Path | None]] = []
    for path in _daily_backups(out_dir):
        if path.name == new_filename:
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            raise BackupError("일일 백업 정보를 읽지 못했습니다") from None
    candidates.append((time.time_ns(), new_filename, None))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return tuple(path.name for _, _, path in candidates[keep:] if path is not None)


def _create_sqlite_snapshot(source_path: Path, temporary_path: Path) -> None:
    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    try:
        source = sqlite3.connect(str(source_path), timeout=30)
        destination = sqlite3.connect(str(temporary_path), timeout=30)
        source.backup(destination)
    except sqlite3.Error:
        raise BackupError("SQLite 온라인 백업에 실패했습니다") from None
    finally:
        if destination is not None:
            destination.close()
        if source is not None:
            source.close()


def _integrity_check(snapshot_path: Path) -> bool:
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(snapshot_path), timeout=30)
        rows = connection.execute("PRAGMA integrity_check").fetchall()
        return len(rows) == 1 and rows[0][0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        if connection is not None:
            connection.close()


def _copy_directory(source: Path, destination: Path) -> None:
    try:
        if not source.exists():
            return
        if not source.is_dir():
            raise BackupError("첨부 파일 원본이 디렉터리가 아닙니다")
        source_resolved = source.resolve()
        destination_resolved = destination.resolve()
        if destination_resolved == source_resolved or source_resolved in destination_resolved.parents:
            raise BackupError("첨부 파일 경로가 백업 디렉터리와 겹칩니다")
        shutil.copytree(source, destination, symlinks=True)
    except BackupError:
        raise
    except (OSError, ValueError):
        raise BackupError("첨부 파일을 복사하지 못했습니다") from None


def _remove_daily_artifacts(path: Path) -> None:
    try:
        path.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        files_dir = path.with_suffix("").with_name(f"{path.stem}.files")
        if files_dir.is_symlink() or files_dir.is_file():
            files_dir.unlink(missing_ok=True)
        elif files_dir.exists():
            shutil.rmtree(files_dir)
    except OSError:
        raise BackupError("오래된 일일 백업을 정리하지 못했습니다") from None


def _prune_daily_backups(out_dir: Path, keep: int) -> tuple[str, ...]:
    if keep <= 0:
        return ()
    try:
        candidates = _daily_backups(out_dir)
        candidates.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    except OSError:
        raise BackupError("일일 백업 정보를 읽지 못했습니다") from None
    removed: list[str] = []
    for path in candidates[keep:]:
        _remove_daily_artifacts(path)
        removed.append(path.name)
    return tuple(removed)


def create_daily_backup(
    db_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    *,
    keep: int = 7,
    include_files: bool = False,
    upload_dir: str | Path | None = None,
    generated_dir: str | Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> BackupResult:
    """Create one verified snapshot and prune only matching daily backups."""
    source_path = Path(db_path).expanduser() if db_path is not None else _default_db_path()
    if not source_path.is_file():
        raise BackupError("데이터베이스 파일을 찾을 수 없습니다")
    target_dir = (
        Path(out_dir).expanduser()
        if out_dir is not None
        else source_path.parent / "backups" / "daily"
    )
    stamp = _timestamp(now)
    filename = f"agent.daily-{stamp}.sqlite3"
    final_path = target_dir / filename
    files_directory = f"agent.daily-{stamp}.files" if include_files else None
    final_files_path = target_dir / files_directory if files_directory else None

    if final_path.exists() or (final_files_path is not None and final_files_path.exists()):
        raise BackupError("같은 시각의 일일 백업이 이미 있습니다")

    planned = _planned_removals(target_dir, keep, filename)
    if dry_run:
        return BackupResult(filename, None, files_directory, planned, dry_run=True)

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise BackupError("백업 디렉터리를 만들지 못했습니다") from None

    temporary_path = target_dir / f".{filename}.{uuid.uuid4().hex}.tmp"
    temporary_files_path = (
        target_dir / f".{files_directory}.{uuid.uuid4().hex}.tmp"
        if files_directory
        else None
    )
    files_published = False
    backup_published = False
    try:
        _create_sqlite_snapshot(source_path, temporary_path)
        if not _integrity_check(temporary_path):
            raise BackupError("백업 사본의 integrity_check가 통과하지 못했습니다")

        if temporary_files_path is not None and final_files_path is not None:
            temporary_files_path.mkdir()
            _copy_directory(
                Path(upload_dir).expanduser() if upload_dir is not None else _default_upload_dir(),
                temporary_files_path / "uploads",
            )
            _copy_directory(
                Path(generated_dir).expanduser()
                if generated_dir is not None
                else _default_generated_dir(),
                temporary_files_path / "generated",
            )
            os.replace(temporary_files_path, final_files_path)
            files_published = True

        os.replace(temporary_path, final_path)
        backup_published = True
        removed = _prune_daily_backups(target_dir, keep)
        size_bytes = final_path.stat().st_size
        return BackupResult(filename, size_bytes, files_directory, removed)
    except BackupError:
        if not backup_published and files_published and final_files_path is not None:
            shutil.rmtree(final_files_path, ignore_errors=True)
        raise
    except (OSError, sqlite3.Error):
        if not backup_published and files_published and final_files_path is not None:
            shutil.rmtree(final_files_path, ignore_errors=True)
        if backup_published:
            raise BackupError("백업은 생성됐지만 보존 정리에 실패했습니다") from None
        raise BackupError("일일 백업을 완료하지 못했습니다") from None
    finally:
        for path in (temporary_path, temporary_files_path):
            if path is None:
                continue
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite WAL 안전 일일 백업")
    parser.add_argument("--db", default=str(_default_db_path()), help="백업할 SQLite 파일")
    parser.add_argument("--out-dir", help="백업 디렉터리(기본: DB 디렉터리/backups/daily)")
    parser.add_argument("--keep", type=int, default=7, help="보존할 일일 백업 수; 0 이하는 정리 안 함")
    parser.add_argument("--include-files", action="store_true", help="업로드·생성 이미지 디렉터리도 복사")
    parser.add_argument("--dry-run", action="store_true", help="파일을 만들거나 삭제하지 않고 계획만 표시")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = create_daily_backup(
            args.db,
            args.out_dir,
            keep=args.keep,
            include_files=args.include_files,
            dry_run=args.dry_run,
        )
    except BackupError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2

    if result.dry_run:
        message = f"미리 보기: {result.filename} 생성 예정"
        if result.files_directory:
            message += f", 첨부 디렉터리 {result.files_directory} 복사 예정"
        if result.removed_backups:
            message += ", 정리 예정: " + ", ".join(result.removed_backups)
        print(message)
        return 0

    message = f"완료: {result.filename} ({result.size_bytes} bytes, integrity_check=ok)"
    if result.files_directory:
        message += f", 첨부 디렉터리 {result.files_directory}"
    if result.removed_backups:
        message += ", 정리: " + ", ".join(result.removed_backups)
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
