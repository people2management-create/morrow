"""APP_TIMEZONE rendering for agent-facing tool output (D12b-calendar-tz).

The database and the REST API keep every instant in UTC. Only the agent tools present
times in the configured app timezone, so the model reads ``2026-12-09T14:00:00+09:00``
instead of a UTC value it would have to shift on its own.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app import config


def app_zone() -> ZoneInfo:
    """The configured ``APP_TIMEZONE`` (``Asia/Seoul`` unless set otherwise)."""
    return ZoneInfo(config.app_timezone())


def as_app_timezone_iso(value: Any) -> Any:
    """Render one stored instant in ``APP_TIMEZONE`` as an ISO 8601 string.

    Only the presentation changes; the caller keeps passing UTC to the database and the
    REST API. A value that is already a date (an all-day event such as ``2026-12-09``) is
    a calendar day rather than an instant, so it is returned untouched. A naive value is
    read as UTC, the storage convention of ``calendar_events``, and anything that cannot
    be parsed is passed through rather than dropped.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        text = value.strip()
        if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
            return value
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return value
    else:
        return value
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(app_zone()).isoformat(timespec="seconds")
