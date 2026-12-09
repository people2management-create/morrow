#!/usr/bin/env python3
"""Summarize Bearer authentication usage from a SQLite database copy.

Examples (run from ``backend/``)::

    python scripts/bearer_usage_report.py --db-copy bearer-copy.sqlite3
    python scripts/bearer_usage_report.py --db-copy copy.sqlite3 --days 14
    python scripts/bearer_usage_report.py --db-copy copy.sqlite3 --days 14 --json

The database copy is opened with SQLite ``mode=ro`` and ``query_only``; this script
never writes, migrates, or connects to a running service. It reads only the audit
event ``auth.bearer_used`` (recorded while ``AUTH_BEARER_AUDIT=1``) and prints the
count per day, User-Agent and route prefix, user IDs truncated to 8 characters.
Zero rows in the window means Bearer can be considered for retirement; any rows
list the clients that must move to cookies first. ``AUTH_ALLOW_BEARER`` itself is
never read or changed here.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

ACTION = "auth.bearer_used"
DEFAULT_DAYS = 30
MIN_DAYS = 1
MAX_DAYS = 365
USER_ID_PREFIX = 8


class ReportInputError(ValueError):
    """Raised for malformed or unavailable report inputs without echoing data."""


def open_snapshot_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing SQLite copy without creating or modifying it."""
    db_path = Path(path).expanduser().resolve()
    if not db_path.is_file():
        raise ReportInputError("DB 사본 파일을 찾을 수 없습니다.")
    uri = f"file:{quote(db_path.as_posix(), safe='/:')}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise ReportInputError("DB 사본을 읽기 전용으로 열지 못했습니다.") from exc


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def _bounded_days(value: int) -> int:
    return max(MIN_DAYS, min(MAX_DAYS, int(value)))


def _details(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_report(
    db_copy: str | Path,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the audit copy and return the aggregate used by the text and JSON output."""
    days = _bounded_days(days)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    since = (moment - timedelta(days=days)).isoformat(timespec="seconds")

    connection = open_snapshot_readonly(db_copy)
    try:
        if not _table_exists(connection, "audit_log"):
            raise ReportInputError("DB 사본에 audit_log 테이블이 없습니다.")
        rows = connection.execute(
            "SELECT user_id, details_json, created_at FROM audit_log "
            "WHERE action=? AND created_at>=? ORDER BY created_at, id",
            (ACTION, since),
        ).fetchall()
    finally:
        connection.close()

    per_bucket: Counter[tuple[str, str, str]] = Counter()
    clients: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        details = _details(row["details_json"])
        user_agent = str(details.get("user_agent") or "")[:120]
        route = str(details.get("route") or "")[:200]
        created_at = str(row["created_at"] or "")
        per_bucket[(created_at[:10], user_agent, route)] += 1
        user_id = str(row["user_id"] or "")
        client = clients.setdefault(
            (user_id, user_agent),
            {"count": 0, "routes": set(), "last_seen": ""},
        )
        client["count"] += 1
        if route:
            client["routes"].add(route)
        client["last_seen"] = max(client["last_seen"], created_at)

    total = len(rows)
    by_day = [
        {"date": date, "user_agent": user_agent, "route": route, "count": count}
        for (date, user_agent, route), count in sorted(per_bucket.items())
    ]
    client_rows = [
        {
            "user_id_prefix": user_id[:USER_ID_PREFIX],
            "user_agent": user_agent,
            "routes": sorted(client["routes"]),
            "count": client["count"],
            "last_seen": client["last_seen"],
        }
        for (user_id, user_agent), client in sorted(
            clients.items(), key=lambda item: (-item[1]["count"], item[0][0])
        )
    ]

    status = "PASS" if total == 0 else "WARN"
    if total == 0:
        summary = f"최근 {days}일 {ACTION} 0건 · 끄기 후보"
    else:
        summary = (
            f"최근 {days}일 {ACTION} {total}건 · 이전이 필요한 클라이언트 "
            f"{len(client_rows)}개"
        )
    return {
        "action": ACTION,
        "days": days,
        "since": since,
        "total": total,
        "status": status,
        "summary": summary,
        "readiness_line": f"AUTH_BEARER_AUDIT 사용량 {status} — {summary}",
        "by_day": by_day,
        "clients": client_rows,
    }


def render_text(report: dict[str, Any]) -> str:
    """Render the report as a Markdown-style table plus the readiness line."""
    lines = [
        "# Bearer 사용량 리포트 (읽기 전용)",
        "",
        f"- 기간: 최근 {report['days']}일 (`{report['since']}` 이후)",
        f"- 감사 이벤트: `{report['action']}`",
        f"- 총 건수: {report['total']}",
        "",
        str(report["readiness_line"]),
        "",
    ]
    if report["total"] == 0:
        lines.append(
            "끄기 후보: 관찰 기간에 Bearer 인증 사용 기록이 없습니다. "
            "단, 점검 기간 내내 `AUTH_BEARER_AUDIT=1`이 켜져 있었는지 먼저 확인하세요."
        )
        return "\n".join(lines)

    lines.extend(["| 일자 | User-Agent | 라우트 접두 | 건수 |", "|---|---|---|---|"])
    for row in report["by_day"]:
        user_agent = row["user_agent"].replace("|", "\\|") or "(없음)"
        route = row["route"] or "(없음)"
        lines.append(f"| {row['date']} | {user_agent} | {route} | {row['count']} |")

    lines.extend(
        [
            "",
            "## 이전이 필요한 클라이언트",
            "",
            "| 사용자 ID 앞 8자 | User-Agent | 라우트 접두 | 건수 | 마지막 사용 |",
            "|---|---|---|---|---|",
        ]
    )
    for client in report["clients"]:
        user_agent = client["user_agent"].replace("|", "\\|") or "(없음)"
        routes = ", ".join(client["routes"]) or "(없음)"
        lines.append(
            f"| {client['user_id_prefix']} | {user_agent} | {routes} | "
            f"{client['count']} | {client['last_seen']} |"
        )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bearer 사용량 리포트 (읽기 전용 DB 사본)"
    )
    parser.add_argument(
        "--db-copy",
        required=True,
        help="읽기 전용으로 열 DB 사본 경로 (운영 DB를 직접 지정하지 마세요)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"관찰 기간(일). 기본 {DEFAULT_DAYS}, 범위 {MIN_DAYS}..{MAX_DAYS}",
    )
    parser.add_argument("--json", action="store_true", help="기계 판독용 JSON으로 출력")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report = build_report(args.db_copy, days=args.days)
    except ReportInputError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error:
        print("오류: DB 사본을 읽지 못했습니다.", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
