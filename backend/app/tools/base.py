from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Type

from pydantic import BaseModel

ToolRisk = Literal["read", "write", "external", "execute"]
ToolHandler = Callable[["ToolContext", dict[str, Any]], "ToolResult"]


@dataclass
class ToolContext:
    user_id: str
    conversation_id: str | None = None
    memory_enabled: bool = True
    untrusted_seen: bool = False
    tool_call_id: str | None = None
    # The user's own words for this turn; the parameter guard compares them with a call.
    instruction: str | None = None
    # Turn-scoped hooks shared by every tool call of one agent turn. A delegated
    # subagent reads them to inherit cancellation and the turn time budget without
    # a second agent loop. Ordinary tools ignore them.
    stop_requested: Callable[[], bool] | None = None
    turn_state: dict[str, Any] = field(default_factory=dict)
    # The allowlist this call runs under, so a delegating tool can derive a subset.
    registry: Any = None


@dataclass
class ToolResult:
    ok: bool
    content: Any
    summary: str
    sources: list[dict[str, Any]] = field(default_factory=list)
    approval_id: str | None = None
    approval_kind: str | None = None
    approval_preview: dict[str, Any] | None = None
    untrusted: bool = False


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    risk: ToolRisk
    run: ToolHandler
    input_model: Type[BaseModel]
    request_approval: ToolHandler | None = None

    def validate_args(self, args: Any) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise ValueError("도구 인자는 JSON 객체여야 합니다.")
        validated = self.input_model.model_validate(args)
        return validated.model_dump(mode="python")


class ToolRegistry:
    """A per-request allowlist. Model-provided names never resolve dynamically."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", tool.name):
            raise ValueError("도구 이름 형식이 올바르지 않습니다.")
        if tool.name in self._tools:
            raise ValueError(f"중복된 도구입니다: {tool.name}")
        if tool.risk not in {"read", "write", "external", "execute"}:
            raise ValueError("도구 위험 등급이 올바르지 않습니다.")
        schema = tool.parameters
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("도구 인자는 JSON Schema object여야 합니다.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise KeyError(f"허용되지 않은 도구입니다: {name}") from exc

    def validate_args(self, name: str, args: Any) -> dict[str, Any]:
        return self.get(name).validate_args(args)

    def openai_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in self._tools.values()
        ]

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def names(self) -> list[str]:
        return list(self._tools)
