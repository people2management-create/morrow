"""Read-only subagent status endpoint (D5a).

``GET /api/subagents/status`` exposes whether real subagents are on and the limits
in effect - never a brief, a result or a child identity beyond the limits.  When
``SUBAGENTS_ENABLED`` is off the route answers 404, matching the hidden feature.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app import config
from app.deps import current_user
from app.services import subagents

router = APIRouter()


@router.get("/api/subagents/status")
def subagents_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if not config.subagents_enabled():
        raise HTTPException(status_code=404, detail="서브에이전트 기능이 꺼져 있습니다.")
    return subagents.status_snapshot()
