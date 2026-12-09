"""Event pushes: an approval is waiting, or a background task finished.

Both events are opt-in (``PUSH_EVENTS_ENABLED``, off by default) and carry a generic
title only. Task titles, tool arguments, conversation content and approval payloads
must never reach a notification: the lock screen is not a private surface.

Duplicates and bursts are absorbed in this process without a migration: the same user
and event kind collapse inside ``PUSH_EVENT_DEDUPE_SECONDS`` (also folded on the device
through the payload ``tag``), and one user may receive at most
``PUSH_EVENT_MAX_PER_HOUR`` event pushes in a rolling hour. Every failure is swallowed
so a notification can never change the outcome of the request that triggered it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any

from app import config
from app.services import push as push_service

logger = logging.getLogger("morrow.push_events")

APPROVAL_PENDING_TITLE = "승인이 필요한 작업이 있습니다"

_KIND_APPROVAL = "approval_pending"
_KIND_BACKGROUND_TASK = "background_task"
_TAGS = {
    _KIND_APPROVAL: "morrow-approval-pending",
    _KIND_BACKGROUND_TASK: "morrow-background-task",
}

_HOUR_SECONDS = 3600.0
_lock = threading.Lock()
_last_sent: dict[tuple[str, str], float] = {}
_sent_times: dict[str, deque[float]] = {}
_clock = time.monotonic


def reset_state() -> None:
    """Forget the in-process dedupe and rate-limit state (used by tests)."""
    with _lock:
        _last_sent.clear()
        _sent_times.clear()


def notify_approval_pending(conn: Any, user_id: str) -> bool:
    """Push once when an approval enters the pending state (high urgency)."""
    return _notify(
        conn,
        user_id,
        kind=_KIND_APPROVAL,
        title=APPROVAL_PENDING_TITLE,
        urgency="high",
    )


def notify_background_task_finished(conn: Any, user_id: str, title: str) -> bool:
    """Push once when a background task stops (done, failed, needs input, canceled)."""
    return _notify(
        conn,
        user_id,
        kind=_KIND_BACKGROUND_TASK,
        title=title,
        urgency=config.push_urgency(),
    )


def _notify(conn: Any, user_id: str, *, kind: str, title: str, urgency: str) -> bool:
    try:
        if not config.push_events_enabled() or not push_service.is_configured():
            return False
        if not _allowed(str(user_id), kind):
            return False
        push_service.send_event_notification(
            conn,
            user_id,
            title=title,
            tag=_TAGS.get(kind, "morrow-event"),
            urgency=urgency,
        )
        return True
    except Exception:
        # No endpoint, payload or provider detail in the log; the caller's work goes on.
        logger.warning("event push skipped after an internal failure")
        return False


def _allowed(user_id: str, kind: str) -> bool:
    now = _clock()
    window = config.push_event_dedupe_seconds()
    limit = config.push_event_max_per_hour()
    with _lock:
        last = _last_sent.get((user_id, kind))
        if window > 0 and last is not None and now - last < window:
            return False
        recent = _sent_times.setdefault(user_id, deque())
        cutoff = now - _HOUR_SECONDS
        while recent and recent[0] < cutoff:
            recent.popleft()
        if len(recent) >= limit:
            return False
        recent.append(now)
        _last_sent[(user_id, kind)] = now
        return True
