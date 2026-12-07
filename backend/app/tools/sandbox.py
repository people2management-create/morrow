from __future__ import annotations

import hashlib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app import config
from app.services.approvals import insert_approval
from app.services.sandbox_runner import MAX_CODE_BYTES, SandboxResult, run_code
from app.database import get_db
from app.tools.base import Tool, ToolContext, ToolResult


class SandboxFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=256)
    content: str = Field(max_length=MAX_CODE_BYTES)


class RunCodeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: str = Field(pattern="^(python|javascript)$")
    code: str = Field(min_length=1, max_length=MAX_CODE_BYTES)
    files: list[SandboxFile] | None = Field(default=None, max_length=20)
    timeout_s: float | None = Field(default=None, gt=0, le=60)


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    return schema


def _preview(language: str, code: str, *, influenced: bool) -> dict[str, Any]:
    return {
        "label": "코드 실행",
        "language": language,
        "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "code_preview": code[:2048],
        "limits": {
            "timeout_s": config.sandbox_timeout(),
            "memory": config.sandbox_memory(),
            "network": config.sandbox_network(),
        },
        "influenced_by_untrusted": influenced,
        "requires_review": True,
    }


def _result(result: SandboxResult) -> ToolResult:
    content = {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exit_code,
        "elapsed_ms": result.elapsed_ms,
        "truncated": result.truncated,
    }
    if result.error:
        content["error"] = result.error
    return ToolResult(
        ok=result.ok,
        content=content,
        summary="코드 실행이 완료됐습니다." if result.ok else (result.error or "코드 실행에 실패했습니다."),
        untrusted=True,
    )


def _execute(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    if not config.sandbox_enabled():
        return ToolResult(False, {"error": "코드 실행이 꺼져 있습니다."}, "코드 실행이 꺼져 있습니다.")
    try:
        files = [dict(item) for item in args.get("files") or []]
        result = run_code(str(args["language"]), str(args["code"]), files, args.get("timeout_s"))
    except ValueError as exc:
        return ToolResult(False, {"error": str(exc)}, str(exc))
    return _result(result)


def request_code_run(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    language = str(args["language"])
    code = str(args["code"])
    preview = _preview(language, code, influenced=ctx.untrusted_seen)
    auto = config.sandbox_auto_run() and config.sandbox_network() == "none" and not ctx.untrusted_seen
    if auto:
        return _execute(ctx, args)
    payload = {
        "language": language,
        "code": code,
        "files": args.get("files") or [],
        "timeout_s": args.get("timeout_s"),
        "code_hash": preview["code_hash"],
        "code_preview": preview["code_preview"],
        "limits": preview["limits"],
    }
    with get_db() as conn:
        approval_id = insert_approval(
            conn, ctx.user_id, "code.run", payload,
            conversation_id=ctx.conversation_id, tool_call_id=ctx.tool_call_id,
            influenced_by_untrusted=ctx.untrusted_seen, source="agent_tool",
        )
    return ToolResult(
        True,
        {"status": "approval_pending", "approval_id": approval_id, "kind": "code.run"},
        "코드 실행 승인을 요청했습니다. 승인 전에는 샌드박스를 실행하지 않습니다.",
        approval_id=approval_id, approval_kind="code.run", approval_preview=preview,
    )


def build_tool() -> Tool:
    return Tool(
        "run_code",
        "승인된 짧은 Python 또는 JavaScript 코드를 격리된 Linux 샌드박스에서 실행합니다.",
        _schema(RunCodeArgs), "execute", _execute, RunCodeArgs, request_code_run,
    )
