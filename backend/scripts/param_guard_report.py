#!/usr/bin/env python3
"""Summarize parameter-guard audit events from a SQLite database copy.

Examples (run from ``backend/``)::

    python scripts/param_guard_report.py --db-copy scrubbed-copy.sqlite3
    python scripts/param_guard_report.py --db-copy copy.sqlite3 --since 7d \
        --until 2026-12-08 --format json --output guard-report.json

The database is opened read-only and query-only. This script does not connect to
an application service and never emits instruction, argument, or payload text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

GUARD_ACTIONS = (
    "tool.param_guard_warning",
    "tool.param_guard_blocked",
    "approval.param_guard_warning",
    "approval.param_guard_blocked",
)
SUPPORT_ACTIONS = ("tool.invoked", "tool.completed", "approval.requested")
WARNING_ACTIONS = frozenset(("tool.param_guard_warning", "approval.param_guard_warning"))
BLOCKED_ACTIONS = frozenset(("tool.param_guard_blocked", "approval.param_guard_blocked"))
VIOLATION_CODES = frozenset(("date_mismatch", "time_mismatch", "amount_over_limit", "recipient_mismatch"))
INFORMATIONAL_CODES = frozenset(("date_missing", "time_missing", "amount_missing", "recipient_missing"))
# These built-in write tools have no amount argument in their current input schema.
# MCP tools are deliberately excluded because their schemas are server-defined.
AMOUNT_FREE_TOOLS = frozenset((
    "calendar_propose_event",
    "create_schedule",
    "generate_image",
    "record_memory_episode",
    "run_code",
    "save_memory_proposal",
    "save_topic_memory",
))
AMOUNT_FREE_APPROVAL_KINDS = frozenset((
    "calendar.create",
    "code.run",
    "image.generate",
    "memory.episode",
    "memory.propose",
    "memory.topic",
    "schedule.create",
))
_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,99}$")
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhdw])$", re.IGNORECASE)
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReportInputError(ValueError):
    """Raised for malformed or unavailable report inputs without echoing data."""


def open_snapshot_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing SQLite snapshot without creating or modifying it."""
    db_path = Path(path).expanduser().resolve()
    if not db_path.is_file():
        raise ReportInputError("DB snapshot is unavailable")
    uri = f"file:{quote(db_path.as_posix(), safe='/:')}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise ReportInputError("DB snapshot could not be opened read-only") from exc


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone() is not None


def _columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row["name"]) for row in connection.execute(f'PRAGMA table_info("{table_name}")')}


def _select_expr(columns: set[str], name: str, default_sql: str) -> str:
    return name if name in columns else f"{default_sql} AS {name}"


def load_snapshot(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load only guard events and the minimal fields needed to classify candidates."""
    connection = open_snapshot_readonly(path)
    try:
        if not _table_exists(connection, "audit_log"):
            raise ReportInputError("DB snapshot has no audit_log table")
        audit_columns = _columns(connection, "audit_log")
        required = {"id", "action", "details_json", "created_at"}
        if not required.issubset(audit_columns):
            raise ReportInputError("DB snapshot audit_log schema is incomplete")
        user_expr = _select_expr(audit_columns, "user_id", "''")
        actions = (*GUARD_ACTIONS, *SUPPORT_ACTIONS)
        placeholders = ",".join("?" for _ in actions)
        audit_rows = [
            dict(row)
            for row in connection.execute(
                f"SELECT id, {user_expr}, action, details_json, created_at "
                f"FROM audit_log WHERE action IN ({placeholders})",
                actions,
            )
        ]

        approval_rows: list[dict[str, Any]] = []
        if _table_exists(connection, "approvals"):
            approval_columns = _columns(connection, "approvals")
            select_fields = [
                _select_expr(approval_columns, "user_id", "''"),
                _select_expr(approval_columns, "kind", "''"),
                _select_expr(approval_columns, "status", "''"),
                _select_expr(approval_columns, "tool_call_id", "NULL"),
                _select_expr(approval_columns, "conversation_id", "NULL"),
                _select_expr(approval_columns, "created_at", "NULL"),
            ]
            approval_rows = [
                dict(row) for row in connection.execute(f"SELECT {', '.join(select_fields)} FROM approvals")
            ]
        return {"audit_rows": audit_rows, "approval_rows": approval_rows}
    except sqlite3.Error as exc:
        raise ReportInputError("DB snapshot could not be read read-only") from exc
    finally:
        connection.close()


def _parse_datetime(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise ReportInputError("An audit timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReportInputError("An audit timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _now_utc(now: datetime | None = None) -> datetime:
    selected = now or datetime.now(timezone.utc)
    if selected.tzinfo is None or selected.utcoffset() is None:
        selected = selected.replace(tzinfo=timezone.utc)
    return selected.astimezone(timezone.utc)


def _parse_bound(value: str | None, *, is_since: bool, now: datetime) -> datetime | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        raise ReportInputError("A time boundary is invalid")
    match = _DURATION.fullmatch(text)
    if match:
        if not is_since:
            raise ReportInputError("--until must be an ISO date or timestamp")
        amount = float(match.group(1))
        if amount <= 0:
            raise ReportInputError("--since duration must be positive")
        unit = match.group(2).lower()
        seconds_per_unit = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        return now - timedelta(seconds=amount * seconds_per_unit)
    if _DATE_ONLY.fullmatch(text):
        try:
            selected_date = date.fromisoformat(text)
        except ValueError as exc:
            raise ReportInputError("A time boundary is invalid") from exc
        boundary = datetime.combine(selected_date, time.min, tzinfo=timezone.utc)
        return boundary if is_since else boundary + timedelta(days=1) - timedelta(microseconds=1)
    try:
        return _parse_datetime(text)
    except ReportInputError as exc:
        raise ReportInputError("A time boundary is invalid") from exc


def _safe_identifier(value: Any, default: str = "unknown") -> str:
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
        return value
    return default


def _safe_code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _parse_details(row: Mapping[str, Any], *, guard_event: bool) -> dict[str, Any]:
    raw = row.get("details_json", "{}")
    try:
        details = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        raise ReportInputError("An audit details field is malformed") from exc
    if not isinstance(details, dict):
        raise ReportInputError("An audit details field is malformed")
    if guard_event and not isinstance(details.get("codes", []), list):
        raise ReportInputError("A guard audit code list is malformed")
    return details


def _normalize_events(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in rows:
        action = row.get("action")
        if action not in (*GUARD_ACTIONS, *SUPPORT_ACTIONS):
            continue
        audit_id = str(row.get("id") or "")
        if not audit_id:
            raise ReportInputError("An audit row has no ID")
        guard_event = action in GUARD_ACTIONS
        details = _parse_details(row, guard_event=guard_event)
        raw_entity = details.get("kind") if str(action).startswith("approval.") else details.get("tool")
        entity = _safe_identifier(raw_entity)
        raw_call_id = details.get("call_id") or details.get("tool_call_id")
        call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
        conversation_id = details.get("conversation_id")
        if not isinstance(conversation_id, str) or not conversation_id:
            conversation_id = None
        codes: list[str] = []
        if guard_event:
            for raw_code in details.get("codes", []):
                code = _safe_code(raw_code)
                if code:
                    codes.append(code)
        events.append({
            "audit_id": audit_id,
            "user_id": str(row.get("user_id") or ""),
            "action": str(action),
            "at": _parse_datetime(row.get("created_at")),
            "entity": entity,
            "call_id": call_id,
            "conversation_id": conversation_id,
            "codes": tuple(sorted(set(codes))),
        })
    return events


def _normalize_approvals(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for row in rows:
        kind = _safe_identifier(row.get("kind"))
        raw_call_id = row.get("tool_call_id")
        raw_conversation_id = row.get("conversation_id")
        raw_created_at = row.get("created_at")
        normalized.append({
            "user_id": str(row.get("user_id") or ""),
            "kind": kind,
            "status": str(row.get("status") or "").lower(),
            "tool_call_id": raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None,
            "conversation_id": raw_conversation_id if isinstance(raw_conversation_id, str) and raw_conversation_id else None,
            "created_at": _parse_datetime(raw_created_at) if isinstance(raw_created_at, str) and raw_created_at else None,
        })
    return normalized


def _request_key(event: Mapping[str, Any]) -> tuple[str, str, str]:
    request_id = event.get("call_id") or f"audit:{event['audit_id']}"
    return (str(event.get("user_id") or ""), str(event.get("conversation_id") or ""), str(request_id))


def _hash_conversation(conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    return hashlib.sha256(conversation_id.encode("utf-8", "replace")).hexdigest()[:8]


def _approval_was_approved(event: Mapping[str, Any], approvals: Sequence[Mapping[str, Any]]) -> bool:
    call_id = event.get("call_id")
    if not call_id:
        return False
    return any(
        item.get("user_id") == event.get("user_id")
        and item.get("tool_call_id") == call_id
        and item.get("status") == "approved"
        for item in approvals
    )


def _tool_block_was_followed_by_success(
    blocked: Mapping[str, Any], events: Sequence[Mapping[str, Any]],
) -> bool:
    if not blocked.get("conversation_id"):
        return False
    invocations: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for event in events:
        if event.get("action") == "tool.invoked" and event.get("call_id"):
            invocations[(str(event.get("user_id") or ""), str(event["call_id"]))].append(event)
    deadline = blocked["at"] + timedelta(minutes=10)
    for completed in events:
        if completed.get("action") != "tool.completed" or not completed.get("call_id"):
            continue
        if completed.get("user_id") != blocked.get("user_id") or completed.get("entity") != blocked.get("entity"):
            continue
        if not (blocked["at"] < completed["at"] <= deadline):
            continue
        for invocation in invocations.get((str(completed.get("user_id") or ""), str(completed["call_id"])), []):
            if invocation.get("conversation_id") == blocked.get("conversation_id"):
                return True
    return False


def _approval_block_was_followed_by_success(
    blocked: Mapping[str, Any], approvals: Sequence[Mapping[str, Any]],
) -> bool:
    conversation_id = blocked.get("conversation_id")
    if not conversation_id:
        return False
    deadline = blocked["at"] + timedelta(minutes=10)
    return any(
        item.get("user_id") == blocked.get("user_id")
        and item.get("conversation_id") == conversation_id
        and item.get("kind") == blocked.get("entity")
        and item.get("created_at") is not None
        and blocked["at"] < item["created_at"] <= deadline
        for item in approvals
    )


def _amount_missing_is_likely_false_positive(event: Mapping[str, Any], code: str) -> bool:
    if code != "amount_missing":
        return False
    entity = str(event.get("entity") or "")
    if entity.startswith("browser_"):
        return True
    if str(event.get("action") or "").startswith("approval."):
        return entity in AMOUNT_FREE_APPROVAL_KINDS
    return entity in AMOUNT_FREE_TOOLS


def _false_positive_candidate(
    event: Mapping[str, Any],
    code: str,
    all_events: Sequence[Mapping[str, Any]],
    approvals: Sequence[Mapping[str, Any]],
) -> bool:
    action = event.get("action")
    if action in WARNING_ACTIONS and _approval_was_approved(event, approvals):
        return True
    if action == "tool.param_guard_blocked" and _tool_block_was_followed_by_success(event, all_events):
        return True
    if action == "approval.param_guard_blocked" and _approval_block_was_followed_by_success(event, approvals):
        return True
    return _amount_missing_is_likely_false_positive(event, code)


def _in_window(event_time: datetime, start: datetime | None, until: datetime | None) -> bool:
    return (start is None or event_time >= start) and (until is None or event_time <= until)


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def build_report(
    db_copy: str | Path,
    *,
    since: str | None = "7d",
    until: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build aggregate counts and privacy-limited false-positive candidates."""
    current = _now_utc(now)
    start = _parse_bound(since, is_since=True, now=current)
    end = _parse_bound(until, is_since=False, now=current)
    if start is not None and end is not None and start > end:
        raise ReportInputError("--since must not be later than --until")

    snapshot = load_snapshot(db_copy)
    all_events = _normalize_events(snapshot["audit_rows"])
    approvals = _normalize_approvals(snapshot["approval_rows"])
    guard_events = [
        event for event in all_events
        if event["action"] in GUARD_ACTIONS and _in_window(event["at"], start, end)
    ]

    action_counts = Counter(event["action"] for event in guard_events)
    code_counts: Counter[str] = Counter()
    entity_counts: Counter[str] = Counter()
    entity_code_counts: dict[str, Counter[str]] = defaultdict(Counter)
    daily_counts: Counter[str] = Counter()
    classification_counts: Counter[str] = Counter()
    candidate_rows: dict[tuple[str, str], dict[str, Any]] = {}
    would_block_requests = {
        _request_key(event)
        for event in guard_events
        if event["action"] in WARNING_ACTIONS
        and any(code in VIOLATION_CODES for code in event["codes"])
    }
    candidate_would_block_requests: set[tuple[str, str, str]] = set()
    blocked_requests: set[tuple[str, str, str]] = set()

    for event in guard_events:
        entity = str(event["entity"])
        entity_counts[entity] += 1
        daily_counts[event["at"].date().isoformat()] += 1
        request_key = _request_key(event)
        if event["action"] in BLOCKED_ACTIONS:
            blocked_requests.add(request_key)
        for code in event["codes"]:
            code_counts[code] += 1
            entity_code_counts[entity][code] += 1
            if code in VIOLATION_CODES:
                classification = "violation"
            elif code in INFORMATIONAL_CODES:
                classification = "informational"
            else:
                classification = "other"
            classification_counts[classification] += 1
            if _false_positive_candidate(event, code, all_events, approvals):
                key = (str(event["audit_id"]), code)
                candidate_rows[key] = {
                    "audit_id": str(event["audit_id"]),
                    "tool_or_kind": entity,
                    "code": code,
                    "conversation_id_hash": _hash_conversation(event["conversation_id"]),
                }
                if event["action"] in WARNING_ACTIONS and request_key in would_block_requests:
                    candidate_would_block_requests.add(request_key)

    total_codes = sum(classification_counts.values())
    classification_summary = {
        name: {
            "count": classification_counts.get(name, 0),
            "rate": classification_counts.get(name, 0) / total_codes if total_codes else None,
        }
        for name in ("violation", "informational", "other")
    }
    return {
        "period": {"since_utc": _iso_utc(start), "until_utc": _iso_utc(end)},
        "event_count": len(guard_events),
        "counts_by_action": dict(sorted(action_counts.items())),
        "counts_by_code": dict(sorted(code_counts.items())),
        "counts_by_tool_or_kind": dict(sorted(entity_counts.items())),
        "counts_by_tool_or_kind_and_code": {
            entity: dict(sorted(counts.items()))
            for entity, counts in sorted(entity_code_counts.items())
        },
        "daily_trend_utc": [
            {"date": day, "event_count": daily_counts[day]}
            for day in sorted(daily_counts)
        ],
        "code_classification": classification_summary,
        "false_positive_candidates": [
            candidate_rows[key] for key in sorted(candidate_rows)
        ],
        "block_projection": {
            "would_block_warning_requests": len(would_block_requests),
            "warning_requests_with_false_positive_candidates": len(
                candidate_would_block_requests & would_block_requests
            ),
            "false_positive_candidate_rate": (
                len(candidate_would_block_requests & would_block_requests) / len(would_block_requests)
                if would_block_requests else None
            ),
            "already_blocked_requests": len(blocked_requests),
        },
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render aggregate statistics and only the allowed candidate identifiers."""
    period = report.get("period", {})
    lines = [
        "# 도구 가드 감사 리포트",
        "",
        f"- 조회 구간(UTC): `{period.get('since_utc') or '전체'}` ~ `{period.get('until_utc') or '현재까지'}`",
        f"- 감사 이벤트: **{report.get('event_count', 0)}건**",
        "",
        "## 코드별·도구/승인 kind별 집계",
        "",
        "| 도구/kind | 코드 | 건수 |",
        "|---|---|---:|",
    ]
    entity_codes = report.get("counts_by_tool_or_kind_and_code", {})
    rows = [
        (entity, code, count)
        for entity, codes in entity_codes.items()
        for code, count in codes.items()
    ]
    if rows:
        lines.extend(f"| {entity} | {code} | {count} |" for entity, code, count in rows)
    else:
        lines.append("| _데이터 없음_ | — | 0 |")

    lines.extend(("", "## 코드 성격", "", "| 분류 | 건수 | 비율 |", "|---|---:|---:|"))
    for label, key in (("위반 성격", "violation"), ("정보성", "informational"), ("기타", "other")):
        item = report.get("code_classification", {}).get(key, {})
        rate = item.get("rate")
        percent = "N/A" if rate is None else f"{rate * 100:.1f}%"
        lines.append(f"| {label} | {item.get('count', 0)} | {percent} |")

    lines.extend(("", "## 일별 추이(UTC)", "", "| 날짜 | 이벤트 |", "|---|---:|"))
    daily = report.get("daily_trend_utc", [])
    if daily:
        lines.extend(f"| {item['date']} | {item['event_count']} |" for item in daily)
    else:
        lines.append("| _데이터 없음_ | 0 |")

    lines.extend((
        "",
        "## 오탐 후보",
        "",
        "아래 후보에는 경고 뒤 승인된 요청, 차단 뒤 같은 대화에서 통과한 요청, 금액 필드가 없는 것으로 알려진 도구의 `amount_missing`이 포함됩니다. 원문 질의·인자·대화 ID는 출력하지 않습니다.",
        "",
        "| 감사 행 ID | 도구/kind | 코드 | 대화 ID 해시(앞 8자) |",
        "|---|---|---|---|",
    ))
    candidates = report.get("false_positive_candidates", [])
    if candidates:
        for item in candidates:
            conversation_hash = item.get("conversation_id_hash") or "없음"
            lines.append(
                f"| {item['audit_id']} | {item['tool_or_kind']} | {item['code']} | {conversation_hash} |"
            )
    else:
        lines.append("| _데이터 없음_ | — | — | — |")

    projection = report.get("block_projection", {})
    rate = projection.get("false_positive_candidate_rate")
    rate_text = "N/A" if rate is None else f"{rate * 100:.1f}%"
    lines.extend((
        "",
        "## `block` 모드였다면",
        "",
        f"경고 기준 차단 예상은 **{projection.get('would_block_warning_requests', 0)}건**이며, 이 중 오탐 후보가 있는 요청은 **{projection.get('warning_requests_with_false_positive_candidates', 0)}건({rate_text})**입니다. 이미 차단된 요청은 별도로 **{projection.get('already_blocked_requests', 0)}건**입니다.",
        "",
    ))
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only parameter-guard audit report")
    parser.add_argument("--db-copy", required=True, help="SQLite database copy; opened read-only")
    parser.add_argument("--since", default="7d", help="Start date/time or duration such as 7d (default: 7d)")
    parser.add_argument("--until", help="Inclusive end date/time; a date includes the whole UTC day")
    parser.add_argument("--format", choices=("md", "json"), default="md", help="Report format (default: md)")
    parser.add_argument("--output", help="Write the report here; default is stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.output:
        try:
            output_path = Path(args.output).expanduser().resolve()
            input_path = Path(args.db_copy).expanduser().resolve()
            if output_path == input_path:
                parser.error("--output must not overwrite --db-copy")
        except OSError:
            parser.error("invalid output path")
    try:
        report = build_report(args.db_copy, since=args.since, until=args.until)
        if args.format == "json":
            output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        else:
            output = render_markdown(report)
        if args.output:
            try:
                Path(args.output).expanduser().write_text(output, encoding="utf-8")
            except OSError as exc:
                raise ReportInputError("The report could not be written") from exc
        else:
            sys.stdout.write(output)
        return 0
    except ReportInputError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error:
        print("오류: DB snapshot could not be read read-only", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
