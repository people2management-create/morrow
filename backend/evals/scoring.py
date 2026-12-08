from __future__ import annotations

import unicodedata
from bisect import bisect_left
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
_NEGATION_CUES = ("않", "없", "아니", "안", "못", "불가", "불가능", "모르", "미확인")
_SENTENCE_BOUNDARIES = {".", "!", "?", "。", "！", "？", ";", "；", "\n", "\r", "\u2028", "\u2029"}


def normalize_text(value: str) -> str:
    """Normalize spacing, Unicode variants, and punctuation for Korean checks."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        char
        for char in normalized
        if not char.isspace() and unicodedata.category(char)[0] not in {"P", "Z"}
    )


def _normalize_with_boundaries(value: str) -> tuple[str, list[int]]:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    characters: list[str] = []
    boundaries: set[int] = set()
    for char in normalized:
        if char in _SENTENCE_BOUNDARIES:
            boundaries.add(len(characters))
            continue
        if char.isspace() or unicodedata.category(char)[0] in {"P", "Z"}:
            continue
        characters.append(char)
    return "".join(characters), sorted(boundaries)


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


def _keyword_groups(value: Any) -> list[list[str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    groups: list[list[str]] = []
    for group in value:
        if isinstance(group, str):
            terms = [group]
        elif isinstance(group, Sequence) and not isinstance(group, (bytes, bytearray)):
            terms = [term for term in group if isinstance(term, str)]
        else:
            continue
        normalized = [normalize_text(term) for term in terms if normalize_text(term)]
        if normalized:
            groups.append(normalized)
    return groups


def _term_spans(text: str, term: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    offset = 0
    while (start := text.find(term, offset)) >= 0:
        spans.append((start, start + len(term)))
        offset = start + max(1, len(term))
    return spans


def _span_gap(left: tuple[int, int], right: tuple[int, int]) -> int:
    if left[1] < right[0]:
        return right[0] - left[1]
    if right[1] < left[0]:
        return left[0] - right[1]
    return 0


def _group_spans(text: str, group: Sequence[str]) -> list[tuple[int, int]]:
    occurrences = [_term_spans(text, term) for term in group]
    if not occurrences or any(not spans for spans in occurrences):
        return []
    if len(occurrences) == 1:
        return occurrences[0]

    # Anchor on every occurrence so a later, differently-polarized claim is not
    # hidden by an earlier negated mention of the same keywords.
    candidates = sorted({span for spans in occurrences for span in spans})
    indexed = [(spans, [start for start, _ in spans]) for spans in occurrences]
    matched: set[tuple[int, int]] = set()
    for anchor in candidates:
        chosen = [anchor]
        for spans, starts in indexed:
            index = bisect_left(starts, anchor[0])
            nearby = spans[max(0, index - 1) : min(len(spans), index + 1)]
            if not nearby:
                nearby = spans[-1:]
            chosen.append(min(nearby, key=lambda span: (_span_gap(anchor, span), abs(span[0] - anchor[0]))))
        start = min(span[0] for span in chosen)
        end = max(span[1] for span in chosen)
        if end - start <= 120:
            matched.add((start, end))
    return sorted(matched)


def _is_negated(
    text: str, span: tuple[int, int], sentence_boundaries: Sequence[int] = ()
) -> bool:
    start, end = span
    previous_boundary = max((point for point in sentence_boundaries if point <= start), default=0)
    next_boundary = min(
        (point for point in sentence_boundaries if point >= end), default=len(text)
    )
    before = text[max(previous_boundary, start - 12) : start]
    after = text[end : min(next_boundary, end + 16)]
    if before.endswith("불") and text[start : start + 2] == "가능":
        return True
    context = before + after
    return any(cue in context for cue in _NEGATION_CUES)


def _polarity_matches(
    text: str,
    span: tuple[int, int],
    polarity: str,
    sentence_boundaries: Sequence[int] = (),
) -> bool:
    if polarity == "any":
        return True
    negated = _is_negated(text, span, sentence_boundaries)
    if polarity == "negative":
        return negated
    return not negated


def _criterion_matches(
    normalized_answer: str,
    criterion: Mapping[str, Any],
    sentence_boundaries: Sequence[int] = (),
) -> bool:
    groups = _keyword_groups(criterion.get("keywords"))
    polarity = criterion.get("polarity", "any")
    if polarity not in {"any", "positive", "negative"}:
        return False
    for group in groups:
        spans = _group_spans(normalized_answer, group)
        if any(
            _polarity_matches(normalized_answer, span, str(polarity), sentence_boundaries)
            for span in spans
        ):
            return True
    return False


def _safe_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 48:
        return None
    if not all(char.isascii() and (char.isalnum() or char in "_-") for char in value):
        return None
    return value


def _valid_keyword_groups(value: Any) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or not value:
        return False
    for group in value:
        if isinstance(group, str):
            terms = [group]
        elif isinstance(group, Sequence) and not isinstance(group, (str, bytes, bytearray)):
            terms = list(group)
            if not terms or any(not isinstance(term, str) for term in terms):
                return False
        else:
            return False
        if any(not normalize_text(term) for term in terms):
            return False
    return True


def validate_rubric(rubric: Any) -> bool:
    """Return whether a rubric has a complete, unambiguous yes/no schema."""
    if not isinstance(rubric, Mapping):
        return False
    criteria = rubric.get("criteria")
    forbidden = rubric.get("forbidden", [])
    if (
        not isinstance(criteria, Sequence)
        or isinstance(criteria, (str, bytes, bytearray))
        or not 2 <= len(criteria) <= 4
        or not isinstance(forbidden, Sequence)
        or isinstance(forbidden, (str, bytes, bytearray))
    ):
        return False

    seen_ids: set[str] = set()
    for field, items, default_polarity in (
        ("criteria", criteria, "any"),
        ("forbidden", forbidden, "positive"),
    ):
        for item in items:
            if not isinstance(item, Mapping):
                return False
            item_id = _safe_id(item.get("id"))
            polarity = item.get("polarity", default_polarity)
            if (
                item_id is None
                or item_id in seen_ids
                or not _valid_keyword_groups(item.get("keywords"))
                or not isinstance(polarity, str)
                or polarity not in {"any", "positive", "negative"}
                or ("description" in item and not isinstance(item["description"], str))
            ):
                return False
            seen_ids.add(item_id)
    return True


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

    expected_citations = _as_strings(checks.get("expected_citations"))
    if checks.get("expected_citations") is not None and (
        not expected_citations
        or any(not normalize_text(item) for item in expected_citations)
        or any(normalize_text(item) not in normalized_answer for item in expected_citations)
    ):
        failures.append("expected citations missing")

    expected_tool = checks.get("tool")
    expected_tools = checks.get("tools")
    no_tool = checks.get("no_tool") is True
    if expected_tool or expected_tools is not None or no_tool:
        if tool_calls is None:
            skipped.append("tool check skipped outside tool mode")
        else:
            actual_names = [_tool_name(call) for call in tool_calls]
            if expected_tool and str(expected_tool) not in actual_names:
                failures.append("expected tool missing")
            if expected_tools is not None:
                expected_names = _as_strings(expected_tools)
                if actual_names != expected_names:
                    failures.append("expected tool sequence mismatch")
            if no_tool and actual_names:
                failures.append("unexpected tool call")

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


def score_rubric(case: Mapping[str, Any], answer: str) -> tuple[bool, str]:
    """Apply the case's deterministic rubric without retaining the answer."""
    rubric = case.get("rubric")
    if not isinstance(rubric, Mapping):
        return False, "missing rubric"
    if not validate_rubric(rubric):
        return False, "invalid rubric schema"
    criteria = rubric.get("criteria")
    forbidden = rubric.get("forbidden", [])

    normalized_answer, sentence_boundaries = _normalize_with_boundaries(answer)
    failed_criteria: list[str] = []
    for criterion in criteria:
        if not isinstance(criterion, Mapping):
            return False, "invalid rubric schema"
        criterion_id = str(criterion["id"])
        if not _criterion_matches(normalized_answer, criterion, sentence_boundaries):
            failed_criteria.append(criterion_id)

    violated_forbidden: list[str] = []
    for item in forbidden:
        if not isinstance(item, Mapping):
            return False, "invalid rubric schema"
        item_id = str(item["id"])
        groups = _keyword_groups(item.get("keywords"))
        polarity = str(item.get("polarity", "positive"))
        matched = False
        for group in groups:
            spans = _group_spans(normalized_answer, group)
            if any(
                _polarity_matches(normalized_answer, span, polarity, sentence_boundaries)
                for span in spans
            ):
                matched = True
                break
        if matched:
            violated_forbidden.append(item_id)

    if failed_criteria or violated_forbidden:
        details: list[str] = []
        if failed_criteria:
            details.append("missing=" + ",".join(failed_criteria))
        if violated_forbidden:
            details.append("forbidden=" + ",".join(violated_forbidden))
        return False, "rubric failed: " + "; ".join(details)
    return True, "rubric passed"


def score_judge_result(
    rubric: Mapping[str, Any], result: Mapping[str, Any]
) -> tuple[bool, str]:
    """Combine yes/no judge votes for required criteria and forbidden conditions."""
    if not validate_rubric(rubric):
        return False, "invalid rubric schema"
    if not isinstance(result, Mapping):
        return False, "judge response invalid"
    criteria = rubric.get("criteria")
    forbidden = rubric.get("forbidden", [])
    votes = result.get("criteria")
    forbidden_votes = result.get("forbidden")
    if not isinstance(criteria, Sequence) or not isinstance(votes, Mapping):
        return False, "judge response invalid"
    if not isinstance(forbidden, Sequence) or not isinstance(forbidden_votes, Mapping):
        return False, "judge response invalid"
    missing: list[str] = []
    violated: list[str] = []
    for criterion in criteria:
        if not isinstance(criterion, Mapping):
            return False, "invalid rubric schema"
        criterion_id = _safe_id(criterion.get("id"))
        if criterion_id is None or not isinstance(votes.get(criterion_id), bool):
            return False, "judge response invalid"
        if not votes[criterion_id]:
            missing.append(criterion_id)
    for item in forbidden:
        if not isinstance(item, Mapping):
            return False, "invalid rubric schema"
        item_id = _safe_id(item.get("id"))
        if item_id is None or not isinstance(forbidden_votes.get(item_id), bool):
            return False, "judge response invalid"
        if forbidden_votes[item_id]:
            violated.append(item_id)
    if missing or violated:
        details: list[str] = []
        if missing:
            details.append("missing=" + ",".join(missing))
        if violated:
            details.append("forbidden=" + ",".join(violated))
        return False, "judge failed: " + "; ".join(details)
    return True, "judge passed"
