"""The ``delegate_task`` tool: hand one isolated sub-task to a child agent (D5a).

Registered only when ``SUBAGENTS_ENABLED`` is on, so with the feature off the model
never sees the tool at all.  The tool only forwards to ``services.subagents``; all
limits, cancellation, approval and audit behaviour lives there.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.tools.base import Tool, ToolContext, ToolResult


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DelegateTaskArgs(StrictInput):
    goal: str = Field(
        min_length=1,
        max_length=2000,
        description="서브에이전트가 수행할 한 가지 일. 결과로 받고 싶은 내용을 구체적으로 적으세요.",
    )
    context: str = Field(
        default="",
        max_length=4000,
        description="서브에이전트가 알아야 할 배경. 부모 대화 기록은 전달되지 않으므로 필요한 맥락만 요약해 적으세요.",
    )
    tools: list[str] | None = Field(
        default=None,
        max_length=20,
        description="서브에이전트에게 줄 도구 이름 목록(선택). 생략하면 부모의 읽기 도구 중 승인이 필요 없는 것만 줍니다.",
    )


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema["additionalProperties"] = False
    return schema


def _run_delegate(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    from app.services import subagents

    requested = args.get("tools")
    return subagents.run_subagent(
        ctx,
        goal=str(args.get("goal") or ""),
        context_brief=str(args.get("context") or ""),
        requested_tools=[str(name) for name in requested] if isinstance(requested, list) else None,
    )


def build_delegate_tool() -> Tool:
    return Tool(
        "delegate_task",
        (
            "독립된 서브에이전트에게 하위 작업 하나를 맡기고 요약만 받습니다. "
            "서브에이전트는 이 대화 기록을 모르는 새 문맥에서, 범위가 정해진 도구만 가지고 실행됩니다. "
            "여러 갈래 조사·정리를 나눠 진행할 때 사용하고, 결과는 참고 자료로만 다루세요. "
            "외부 변경은 서브에이전트도 사용자 승인 없이 실행하지 못합니다."
        ),
        _schema(DelegateTaskArgs),
        "read",
        _run_delegate,
        DelegateTaskArgs,
    )
