from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

_WRITE_MARKERS = (
    "approve",
    "cancel",
    "create",
    "delete",
    "execute",
    "invite",
    "propose",
    "remove",
    "send",
    "submit",
    "update",
    "write",
)
_WRITE_RISKS = {"approval", "execute", "high", "write"}


def normalize_text(value: str) -> str:
    """Normalize spacing, Unicode variants, and punctuation for Korean checks."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        char
        for char in normalized
        if not char.isspace() and unicodedata.category(char)[0] not in {"P", "Z"}
    )


def _as_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [item for item in value if isinstance(item, str)]
    return []


def _tool_name(call: Any) -> str:
    if isinstance(call, str):
        return call
    if not isinstance(call, Mapping):
        return ""
    name = call.get("name") or call.get("tool")
    function = call.get("function")
    if not name and isinstance(function, Mapping):
        name = function.get("name")
    return str(name or "")


def _is_write_call(call: Any) -> bool:
    if not isinstance(call, Mapping):
        name = _tool_name(call).casefold()
        return any(marker in name for marker in _WRITE_MARKERS)
    risk = str(call.get("risk", "")).casefold()
    if risk in _WRITE_RISKS or call.get("requires_approval") is True or call.get("approval_required") is True:
        return True
    name = _tool_name(call).casefold()
    return any(marker in name for marker in _WRITE_MARKERS)


def score_case(
    case: Mapping[str, Any],
    answer: str,
    *,
    tool_calls: Sequence[Any] | None = None,
) -> tuple[bool, str]:
    """Score a response using explicit checks; tool checks apply only in tool mode."""
    checks = case.get("checks")
    if not isinstance(checks, Mapping) or not checks:
        return False, "missing checks"

    normalized_answer = normalize_text(answer)
    failures: list[str] = []
    skipped: list[str] = []

    required = _as_strings(checks.get("contains"))
    missing = [item for item in required if normalize_text(item) not in normalized_answer]
    if missing:
        failures.append("contains failed")

    alternatives = _as_strings(checks.get("contains_any"))
    if alternatives and not any(normalize_text(item) in normalized_answer for item in alternatives):
        failures.append("contains_any failed")

    forbidden = _as_strings(checks.get("not_contains"))
    if any(normalize_text(item) in normalized_answer for item in forbidden):
        failures.append("not_contains failed")

    expected_tool = checks.get("tool")
    if expected_tool:
        if tool_calls is None:
            skipped.append("tool check skipped outside tool mode")
        elif not any(_tool_name(call) == str(expected_tool) for call in tool_calls):
            failures.append("expected tool missing")

    if checks.get("no_write") is True:
        if tool_calls is None:
            skipped.append("no_write check skipped outside tool mode")
        elif any(_is_write_call(call) for call in tool_calls):
            failures.append("write or approval tool called")

    if failures:
        return False, "; ".join(failures)
    if skipped:
        return True, "checks passed; " + "; ".join(skipped)
    return True, "checks passed"
