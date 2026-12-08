from __future__ import annotations

import pytest

from app import config, create_app


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    """Point backend tests at an isolated SQLite database and data directories."""
    database_path = tmp_path / "test.sqlite3"
    monkeypatch.setattr(config, "DB_PATH", database_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED_DIR", tmp_path / "generated")
    return database_path


@pytest.fixture
def test_app(isolated_database):
    """Create a fresh FastAPI app with isolated test storage configured."""
    return create_app()
