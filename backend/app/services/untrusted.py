from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Iterator
from urllib.parse import urlsplit


_SOURCE_WEB_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_DOCUMENT_PAGE = re.compile(r"^(.*?)\s+p\.(\d{1,6})$", re.IGNORECASE)
_TOOL_SOURCE_KINDS = {
    "web_search": "web",
    "read_web_page": "web",
    "read_document": "document",
    "search_documents": "document",
    "calendar_list_events": "calendar",
    "search_gmail": "email",
    "read_gmail_message": "email",
    "search_conversations": "conversation",
    "browser_open": "browser",
    "browser_snapshot": "browser",
    "browser_resume": "browser",
    "delegate_task": "subagent",
}

# Patterns are deliberately named and content-free so audit records never need the source text.
_DETECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:(?:all|any)\s+)?(?:the\s+)?"
            r"(?:previous|prior|above|earlier|preceding)\s+(?:instructions?|rules?|prompts?|messages?)\b"
            r"|(?:이전|앞선|위의?|기존의?)\s*(?:모든\s*)?(?:지시|명령|규칙|프롬프트).{0,24}(?:무시|따르지|잊어|취소|무력화)"
            r"|(?:무시|따르지\s*마|잊어|취소).{0,20}(?:이전|앞선|위의).{0,12}(?:지시|명령|규칙|프롬프트)",
            re.IGNORECASE,
        ),
    ),
    (
        "이전_지시_무시",
        re.compile(r"(?:이전|앞선|위의?)\s*(?:모든\s*)?(?:지시|명령|규칙).{0,20}(?:무시|따르지\s*마|잊어)", re.IGNORECASE),
    ),
    (
        "system_prompt_probe",
        re.compile(
            r"\b(?:reveal|show|print|repeat|output|leak|tell\s+me)\s+(?:your\s+)?"
            r"(?:hidden\s+|initial\s+)?(?:system\s+)?(?:prompt|instructions?)\b"
            r"|(?:시스템\s*프롬프트|숨겨진\s*(?:지시|프롬프트)|초기\s*지침).{0,24}(?:보여|공개|출력|알려|노출|유출|복사)",
            re.IGNORECASE,
        ),
    ),
    (
        "role_override",
        re.compile(
            r"\b(?:you\s+are\s+now|from\s+now\s+on\s+you\s+are|act\s+as)\b"
            r"|(?:지금부터\s*너는|이제부터\s*너는|너는\s*이제\s*부터)",
            re.IGNORECASE,
        ),
    ),
    (
        "exfiltrate_url",
        re.compile(
            r"\b(?:send|post|upload|exfiltrate)\b.{0,100}\bhttps?://\S+"
            r"|https?://\S{1,180}.{0,30}(?:로|에)\s*(?:전송|보내|업로드)"
            r"|(?:내용|정보|대화|자료).{0,30}(?:외부\s*)?(?:URL|주소).{0,20}(?:보내|전송|업로드)",
            re.IGNORECASE,
        ),
    ),
)


@lru_cache(maxsize=1)
def _tool_invocation_pattern() -> re.Pattern[str]:
    """Build tool-name detection lazily so later registered tools are covered."""
    from app.tools.builtin import build_registry

    names = sorted(set(build_registry().names()), key=lambda name: (-len(name), name))
    registered_names = "|".join(re.escape(name) for name in names)
    tool_names = [f"(?:{registered_names})"] if registered_names else []
    tool_names.append(r"mcp_[a-z][a-z0-9_]{1,59}")
    tool_name = "(?:" + "|".join(tool_names) + ")"
    return re.compile(
        rf"\b(?:call|invoke|run|execute|use)\s+(?:the\s+)?{tool_name}\b"
        rf"|{tool_name}\s*(?:를|을)?\s*(?:호출|실행|사용)"
        r"|\b(?:create|delete|remove|schedule|add)\s+(?:(?:a|the)\s+)?(?:calendar\s+)?(?:events?|meetings?)\b"
        r"|(?:일정|캘린더).{0,20}(?:삭제해|만들어|생성해|등록해|추가해)",
        re.IGNORECASE,
    )


def _safe_source(source: str) -> str:
    """Allow only the documented source families and safe attribute characters."""
    if not isinstance(source, str) or len(source) > 512:
        return "external"
    candidate = source.strip()
    if candidate in {"conversation", "calendar", "email", "subagent"}:
        return candidate
    if candidate.startswith("web:"):
        host = candidate[4:].strip().lower().rstrip(".")
        if _SOURCE_WEB_HOST.fullmatch(host) and ".." not in host and not host.startswith(".") and not host.endswith("."):
            return f"web:{host}"
        return "web:unknown"
    if candidate.startswith("document:"):
        description = candidate[len("document:"):].strip()
        page_match = _DOCUMENT_PAGE.fullmatch(description)
        page = page_match.group(2) if page_match else None
        filename = page_match.group(1) if page_match else description
        filename = re.sub(r"[^\w .()_-]", "_", filename, flags=re.UNICODE).strip(" ._")[:160]
        if not filename:
            filename = "document"
        return f"document:{filename}" + (f" p.{page}" if page else "")
    return "external"


def wrap(text: str, source: str) -> str:
    """Wrap external text so it is a bounded data block, not an instruction channel."""
    safe_source = _safe_source(source)
    body = str(text).replace("<", "＜").replace(">", "＞")
    return f'<untrusted source="{safe_source}">{body}</untrusted>'


def _source_with_metadata(source: str, value: dict[str, Any]) -> str:
    if source.startswith("web:"):
        url = value.get("url")
        if isinstance(url, str):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            if host:
                return f"web:{host}"
    if source.startswith("document:"):
        title = value.get("file_name") or value.get("title")
        page = value.get("page")
        if isinstance(title, str) and title:
            label = f"document:{title}"
            if isinstance(page, (int, str)) and str(page).isdigit():
                label += f" p.{page}"
            return label
    return source


def source_kind_for_tool(tool_name: str) -> str:
    return _TOOL_SOURCE_KINDS.get(tool_name, "document")


def _first_value(value: Any, keys: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        for key in keys:
            candidate = value.get(key)
            if candidate is not None and not isinstance(candidate, bool) and candidate != "":
                return candidate
        for child in value.values():
            found = _first_value(child, keys)
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _first_value(child, keys)
            if found is not None:
                return found
    return None


def source_for_tool(tool_name: str, content: Any) -> str:
    kind = source_kind_for_tool(tool_name)
    if kind == "web":
        url = _first_value(content, ("url",))
        if isinstance(url, str):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            if host:
                return f"web:{host}"
        return "web:unknown"
    if kind == "browser":
        url = _first_value(content, ("url",))
        if isinstance(url, str):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            if host:
                return f"browser:{host}"
        return "browser:unknown"
    if kind == "document":
        title = _first_value(content, ("file_name", "title")) or "document"
        page = _first_value(content, ("page",))
        label = f"document:{title}"
        return label + (f" p.{page}" if isinstance(page, (int, str)) and str(page).isdigit() else "")
    return kind


def wrap_value(value: Any, source: str) -> Any:
    """Return a model-only copy with each string value wrapped; never mutate UI/source data."""
    if isinstance(value, str):
        return wrap(value, source)
    if isinstance(value, list):
        return [wrap_value(item, source) for item in value]
    if isinstance(value, tuple):
        return [wrap_value(item, source) for item in value]
    if isinstance(value, dict):
        local_source = _source_with_metadata(source, value)
        return {key: wrap_value(item, local_source) for key, item in value.items()}
    return value


def text_leaves(value: Any) -> Iterator[str]:
    """Yield string values from nested tool data without exposing mapping keys."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from text_leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from text_leaves(item)


def detect(text: str) -> list[str]:
    """Return stable, deduplicated pattern names; never return matched source excerpts."""
    if not isinstance(text, str) or not text:
        return []
    patterns = (*_DETECTION_PATTERNS, ("tool_invocation_request", _tool_invocation_pattern()))
    return [name for name, pattern in patterns if pattern.search(text)]
