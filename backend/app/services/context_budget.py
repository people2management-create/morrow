"""Prompt context budgeting with a compatibility-preserving disabled mode."""
from __future__ import annotations
from collections.abc import Callable, Sequence
from typing import Any
from app import config

DEFAULT_RECENT_MESSAGES = 12

def estimate_tokens(text: str) -> int:
    chars_per_token = max(1, config.context_chars_per_token())
    return max(1, (len(text) + chars_per_token - 1) // chars_per_token)

def message_tokens(message: dict[str, Any]) -> int:
    return estimate_tokens(str(message.get("content") or "")) + 4

def within_budget(messages: Sequence[dict[str, Any]], budget: int) -> bool:
    return budget <= 0 or sum(message_tokens(message) for message in messages) <= budget

def choose_context(
    history: Sequence[dict[str, Any]],
    *,
    budget: int,
    summarize: Callable[[Sequence[dict[str, Any]]], str | None] | None = None,
    summary: str | None = None,
) -> list[dict[str, str]]:
    """Return a system-ready history, retaining the newest message first-class.

    With budget 0 this intentionally matches the legacy ``LIMIT 12`` behavior.
    """
    normalized = [{"role": str(row.get("role")), "content": str(row.get("content") or "")} for row in history]
    if budget <= 0:
        return normalized[-DEFAULT_RECENT_MESSAGES:]
    if within_budget(normalized, budget):
        return normalized
    # Keep as many newest messages as possible while reserving room for a summary.
    recent: list[dict[str, str]] = []
    used = 0
    for message in reversed(normalized):
        cost = message_tokens(message)
        if recent and used + cost > budget:
            break
        recent.insert(0, message)
        used += cost
    cutoff = len(normalized) - len(recent)
    old = normalized[:cutoff]
    if not old:
        return recent[-1:]
    compact = summary
    if compact is None and summarize is not None:
        compact = summarize(old)
    if compact:
        summary_message = {"role": "system", "content": compact}
        while recent and not within_budget([summary_message, *recent], budget):
            recent.pop(0)
        if within_budget([summary_message, *recent], budget):
            return [summary_message, *recent]
    # A failed/oversized summary must never prevent the latest user question.
    return recent[-max(1, min(DEFAULT_RECENT_MESSAGES, len(recent))):]
