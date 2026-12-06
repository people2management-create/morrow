"""Runtime configuration for the backend package."""

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR / "data" / "agent.sqlite3")))
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(APP_DIR / "data" / "uploads")))
GENERATED_DIR = Path(os.getenv("GENERATED_IMAGE_DIR", str(APP_DIR / "data" / "generated")))
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SESSION_DAYS = 14
