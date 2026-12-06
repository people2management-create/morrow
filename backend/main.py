"""Backward-compatible ASGI entry point: ``uvicorn main:app``."""

from app import app
from app.config import APP_DIR, DB_PATH, GENERATED_DIR, MAX_UPLOAD_BYTES, SESSION_DAYS, UPLOAD_DIR
from app.database import get_db, init_db
from app.shared import *  # noqa: F401,F403 - preserve legacy helper imports for local callers/tests
