from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import param_guard_report as report


NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def _create_snapshot(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE audit_log (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                action TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE approvals (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                tool_call_id TEXT,
                conversation_id TEXT,
                created_at TEXT NOT NULL
            );
            """
        )


def _add_audit(
    path: Path,
    audit_id: str,
    action: str,
    details: dict,
    created_at: str,
    *,
    user_id: str = "synthetic-user",
) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
            (audit_id, user_id, action, json.dumps(details), created_at),
        )


def _add_approval(
    path: Path,
    approval_id: str,
    kind: str,
    status: str,
    tool_call_id: str | None,
    conversation_id: str | None,
    created_at: str,
    *,
    user_id: str = "synthetic-user",
) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO approvals(id,user_id,kind,status,tool_call_id,conversation_id,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (approval_id, user_id, kind, status, tool_call_id, conversation_id, created_at),
        )


def _create_report_snapshot(path: Path) -> None:
    _create_snapshot(path)
    _add_audit(
        path,
        "audit-warning-tool",
        "tool.param_guard_warning",
        {
            "tool": "calendar_propose_event",
            "call_id": "call-approved",
            "conversation_id": "private-conversation-a",
            "codes": ["date_mismatch", "amount_missing"],
            "argument_text": "RAW_ARGUMENT_MUST_NOT_APPEAR",
        },
        "2026-12-01T12:00:00+00:00",
    )
    _add_audit(
        path,
        "audit-warning-approval",
        "approval.param_guard_warning",
        {
            "kind": "calendar.create",
            "tool_call_id": "call-approved",
            "conversation_id": "private-conversation-a",
            "codes": ["date_mismatch"],
        },
        "2026-12-01T12:00:01+00:00",
    )
    _add_approval(
        path,
        "approval-approved",
        "calendar.create",
        "approved",
        "call-approved",
        "private-conversation-a",
        "2026-12-01T12:00:02+00:00",
    )

    _add_audit(
        path,
        "tool-invoked-blocked",
        "tool.invoked",
        {"tool": "create_schedule", "call_id": "call-blocked", "conversation_id": "private-conversation-b"},
        "2026-12-01T12:05:00+00:00",
    )
    _add_audit(
        path,
        "audit-blocked-tool",
        "tool.param_guard_blocked",
        {
            "tool": "create_schedule",
            "call_id": "call-blocked",
            "conversation_id": "private-conversation-b",
            "codes": ["time_mismatch"],
        },
        "2026-12-01T12:05:01+00:00",
    )
    _add_audit(
        path,
        "tool-invoked-corrected",
        "tool.invoked",
        {"tool": "create_schedule", "call_id": "call-corrected", "conversation_id": "private-conversation-b"},
        "2026-12-01T12:08:00+00:00",
    )
    _add_audit(
        path,
        "tool-completed-corrected",
        "tool.completed",
        {"tool": "create_schedule", "call_id": "call-corrected", "status": "approval_pending"},
        "2026-12-01T12:08:02+00:00",
    )

    _add_audit(
        path,
        "audit-blocked-approval",
        "approval.param_guard_blocked",
        {
            "kind": "schedule.create",
            "tool_call_id": "call-approval-blocked",
            "conversation_id": "private-conversation-c",
            "codes": ["amount_over_limit"],
        },
        "2026-12-01T12:10:00+00:00",
    )
    _add_approval(
        path,
        "approval-corrected",
        "schedule.create",
        "pending",
        "call-approval-corrected",
        "private-conversation-c",
        "2026-12-01T12:15:00+00:00",
    )

    _add_audit(
        path,
        "audit-warning-mcp",
        "tool.param_guard_warning",
        {
            "tool": "mcp_custom_action",
            "call_id": "call-mcp",
            "conversation_id": "private-conversation-d",
            "codes": ["amount_missing"],
        },
        "2026-12-01T12:20:00+00:00",
    )
    _add_audit(
        path,
        "audit-warning-info-only",
        "tool.param_guard_warning",
        {
            "tool": "browser_click",
            "call_id": "call-info-only",
            "conversation_id": "private-conversation-e",
            "codes": ["amount_missing"],
        },
        "2026-12-01T12:25:00+00:00",
    )
    _add_audit(
        path,
        "audit-outside-window",
        "tool.param_guard_warning",
        {
            "tool": "create_schedule",
            "call_id": "call-old",
            "conversation_id": "private-conversation-old",
            "codes": ["date_mismatch"],
        },
        "2026-11-01T12:00:00+00:00",
    )


def test_aggregates_all_guard_events_and_limits_candidate_fields(tmp_path):
    db_path = tmp_path / "audit-copy.sqlite3"
    _create_report_snapshot(db_path)
    original_bytes = db_path.read_bytes()
    original_mtime = db_path.stat().st_mtime_ns

    result = report.build_report(
        db_path,
        since="2026-12-01",
        until="2026-12-01",
        now=NOW,
    )

    assert result["event_count"] == 6
    assert result["counts_by_action"] == {
        "approval.param_guard_blocked": 1,
        "approval.param_guard_warning": 1,
        "tool.param_guard_blocked": 1,
        "tool.param_guard_warning": 3,
    }
    assert result["counts_by_code"] == {
        "amount_missing": 3,
        "amount_over_limit": 1,
        "date_mismatch": 2,
        "time_mismatch": 1,
    }
    assert result["counts_by_tool_or_kind"]["calendar_propose_event"] == 1
    assert result["counts_by_tool_or_kind"]["calendar.create"] == 1
    assert result["daily_trend_utc"] == [{"date": "2026-12-01", "event_count": 6}]
    assert result["code_classification"]["violation"]["count"] == 4
    assert result["code_classification"]["informational"]["count"] == 3

    candidates = result["false_positive_candidates"]
    candidate_keys = {(item["audit_id"], item["code"]) for item in candidates}
    assert candidate_keys == {
        ("audit-warning-tool", "amount_missing"),
        ("audit-warning-tool", "date_mismatch"),
        ("audit-warning-approval", "date_mismatch"),
        ("audit-warning-info-only", "amount_missing"),
        ("audit-blocked-tool", "time_mismatch"),
        ("audit-blocked-approval", "amount_over_limit"),
    }
    assert all(set(item) == {"audit_id", "tool_or_kind", "code", "conversation_id_hash"} for item in candidates)
    expected_hash = hashlib.sha256(b"private-conversation-a").hexdigest()[:8]
    assert next(item for item in candidates if item["audit_id"] == "audit-warning-tool")["conversation_id_hash"] == expected_hash

    projection = result["block_projection"]
    assert projection["would_block_warning_requests"] == 1
    assert projection["warning_requests_with_false_positive_candidates"] == 1
    assert projection["false_positive_candidate_rate"] == 1.0
    assert projection["already_blocked_requests"] == 2
    serialized = json.dumps(result, ensure_ascii=False)
    assert "RAW_ARGUMENT_MUST_NOT_APPEAR" not in serialized
    assert "private-conversation" not in serialized
    assert "synthetic-user" not in serialized
    assert db_path.read_bytes() == original_bytes
    assert db_path.stat().st_mtime_ns == original_mtime


def test_snapshot_connection_is_query_only(tmp_path):
    db_path = tmp_path / "read-only.sqlite3"
    _create_snapshot(db_path)
    before = db_path.read_bytes()
    connection = report.open_snapshot_readonly(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_not_exist(id INTEGER)")
    finally:
        connection.close()
    assert db_path.read_bytes() == before


def test_empty_audit_log_returns_zero_counts(tmp_path):
    db_path = tmp_path / "empty.sqlite3"
    _create_snapshot(db_path)

    result = report.build_report(db_path, since=None, now=NOW)

    assert result["event_count"] == 0
    assert result["counts_by_code"] == {}
    assert result["false_positive_candidates"] == []
    assert result["block_projection"]["would_block_warning_requests"] == 0
    assert result["block_projection"]["false_positive_candidate_rate"] is None


def test_window_filters_guard_events_but_keeps_later_evidence(tmp_path):
    db_path = tmp_path / "window.sqlite3"
    _create_report_snapshot(db_path)

    result = report.build_report(
        db_path,
        since="2026-12-01T12:05:01Z",
        until="2026-12-01T12:10:00Z",
        now=NOW,
    )

    assert result["event_count"] == 2
    assert {item["audit_id"] for item in result["false_positive_candidates"]} == {
        "audit-blocked-tool",
        "audit-blocked-approval",
    }


def test_json_cli_and_markdown_summary_omit_raw_values(tmp_path, capsys):
    db_path = tmp_path / "cli.sqlite3"
    output_path = tmp_path / "guard-report.json"
    _create_report_snapshot(db_path)

    assert report.main([
        "--db-copy", str(db_path),
        "--since", "2026-12-01",
        "--until", "2026-12-01",
        "--format", "json",
        "--output", str(output_path),
    ]) == 0
    parsed = json.loads(output_path.read_text(encoding="utf-8"))
    assert parsed["event_count"] == 6
    assert "RAW_ARGUMENT_MUST_NOT_APPEAR" not in output_path.read_text(encoding="utf-8")

    markdown = report.render_markdown(parsed)
    assert "block` 모드였다면" in markdown
    assert "100.0%" in markdown
    assert "RAW_ARGUMENT_MUST_NOT_APPEAR" not in markdown
    assert "private-conversation" not in markdown
    assert capsys.readouterr().out == ""


def test_invalid_time_window_is_rejected_without_echoing_input(tmp_path):
    db_path = tmp_path / "window-invalid.sqlite3"
    _create_snapshot(db_path)

    with pytest.raises(report.ReportInputError, match="--since must not be later"):
        report.build_report(
            db_path,
            since="2026-12-02",
            until="2026-12-01",
            now=NOW,
        )


def test_malformed_guard_json_reports_generic_error(tmp_path):
    db_path = tmp_path / "malformed.sqlite3"
    _create_snapshot(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO audit_log(id,user_id,action,details_json,created_at) VALUES(?,?,?,?,?)",
            ("audit-bad", "synthetic-user", "tool.param_guard_warning", "NOT_SECRET_BUT_INVALID", "2026-12-01T00:00:00Z"),
        )

    with pytest.raises(report.ReportInputError, match="details field is malformed") as exc_info:
        report.build_report(db_path, since=None, now=NOW)
    assert "NOT_SECRET_BUT_INVALID" not in str(exc_info.value)
