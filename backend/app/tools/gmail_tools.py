"""Read-only Gmail tools (D8-gmail-read).

``search_gmail`` and ``read_gmail_message`` are the only two tools, both
``read`` risk. No send, modify, delete or label tool exists, and the module
must never grow one: the OAuth scope is ``gmail.readonly``.

Every mail string (subject, sender, date, snippet, body, attachment name) is
marked ``untrusted`` so :mod:`app.services.untrusted` wraps it in an
``<untrusted source="email">`` block before the model sees it. A message body
is the strongest prompt-injection path into the agent, so it is data only.

Audit records carry a result count and SHA-256 message-ID hashes -- never the
query text, a subject, an address or a body.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.database import get_db
from app.services import gmail
from app.services.gmail import GmailError
from app.shared import audit
from app.tools.base import Tool, ToolContext, ToolRegistry, ToolResult

_WRAPPED_ID = re.compile(r"^\s*<untrusted[^>]*>(.*?)</untrusted>\s*$", re.DOTALL)


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchGmailArgs(StrictInput):
    query: str = Field(
        min_length=1,
        max_length=512,
        description="Gmail 검색어. 예: from:someone@example.com, subject:회의, newer_than:7d",
    )
    max_results: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="결과 수(1–10). 생략하면 기본 설정값을 씁니다.",
    )


class ReadGmailMessageArgs(StrictInput):
    message_id: str = Field(
        min_length=1,
        max_length=256,
        description="search_gmail 결과의 message_id",
    )


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    return schema


def _error(exc: GmailError) -> ToolResult:
    return ToolResult(ok=False, content=exc.as_content(), summary=exc.message)


def _clean_message_id(value: str) -> str:
    """Accept an ID copied out of an ``<untrusted>`` block as well as a bare one."""
    text = str(value).strip()
    match = _WRAPPED_ID.match(text)
    if match:
        text = match.group(1).strip()
    return text


def _audit_search(user_id: str, result: dict[str, Any]) -> None:
    details = {
        "count": int(result.get("count") or 0),
        "max_results": int(result.get("max_results") or 0),
        "message_ids": [gmail.message_id_hash(row["message_id"]) for row in result.get("messages", [])],
    }
    with get_db() as conn:
        audit(conn, user_id, "gmail.search", details)


def _audit_read(user_id: str, message_id: str, result: dict[str, Any]) -> None:
    details = {
        "message_id_sha256": gmail.message_id_hash(message_id),
        "body_chars": int(result.get("body_chars") or 0),
        "attachments": len(result.get("attachments") or []),
    }
    with get_db() as conn:
        audit(conn, user_id, "gmail.read", details)


def _run_search(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    try:
        result = gmail.search_messages(ctx.user_id, args["query"], args.get("max_results"))
    except GmailError as exc:
        return _error(exc)
    _audit_search(ctx.user_id, result)
    count = result["count"]
    return ToolResult(
        ok=True,
        content=result,
        summary=f"메일 {count}건을 찾았습니다. 제목·보낸 사람·날짜·짧은 미리보기만 포함합니다.",
        untrusted=True,
    )


def _run_read(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    message_id = _clean_message_id(args["message_id"])
    try:
        result = gmail.read_message(ctx.user_id, message_id)
    except GmailError as exc:
        return _error(exc)
    _audit_read(ctx.user_id, message_id, result)
    attachment_count = len(result["attachments"])
    return ToolResult(
        ok=True,
        content=result,
        summary=f"메일 본문을 읽었습니다. 첨부 {attachment_count}개는 이름·크기만 표시합니다.",
        untrusted=True,
    )


def build_gmail_tools() -> tuple[Tool, Tool]:
    return (
        Tool(
            "search_gmail",
            "연결된 Gmail에서 메일을 검색합니다. 제목·보낸 사람·날짜·짧은 미리보기만 반환하며, 보내기·수정·삭제·라벨 변경은 하지 않습니다.",
            _schema(SearchGmailArgs),
            "read",
            _run_search,
            SearchGmailArgs,
        ),
        Tool(
            "read_gmail_message",
            "search_gmail이 돌려준 메시지 ID로 메일 한 통을 읽습니다. 본문 텍스트와 첨부 이름·크기만 반환하며 첨부 파일은 내려받지 않습니다.",
            _schema(ReadGmailMessageArgs),
            "read",
            _run_read,
            ReadGmailMessageArgs,
        ),
    )


def register_gmail_tools(registry: ToolRegistry) -> None:
    for tool in build_gmail_tools():
        registry.register(tool)
