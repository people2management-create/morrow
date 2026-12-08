"""Regression coverage for the W7 parameter-guard parser gaps."""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app.services import param_guard

SEOUL = ZoneInfo("Asia/Seoul")


def _dates(text: str, now: datetime) -> frozenset[date]:
    return param_guard.extract_constraints(text, now=now, timezone_name="Asia/Seoul").dates


def test_day_and_week_offsets_use_the_local_base_date_and_merge_duplicates():
    now = datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc)
    dates = _dates("1일 뒤와 1일 후, 2주 뒤 그리고 2주 후", now)

    # The Seoul-local date is already 2027-01-01 at this UTC instant.
    assert dates == frozenset({date(2027, 1, 2), date(2027, 1, 15)})


def test_month_end_handles_leap_february_and_december_rollover():
    leap_february = datetime(2024, 2, 10, 9, 0, tzinfo=SEOUL)
    assert _dates("이번 달 말, 월말, 말일", leap_february) == frozenset({date(2024, 2, 29)})
    assert _dates("다음 달 말", leap_february) == frozenset({date(2024, 3, 31)})

    december = datetime(2026, 12, 8, 9, 0, tzinfo=SEOUL)
    assert _dates("다음 달 말", december) == frozenset({date(2027, 1, 31)})
    assert _dates("다음 달 1일", december) == frozenset({date(2027, 1, 1)})


def test_next_month_day_rejects_invalid_dates_and_weekday_has_monday_sunday_range():
    now = datetime(2026, 12, 8, 9, 0, tzinfo=SEOUL)
    assert _dates("다음 달 31일", now) == frozenset({date(2027, 1, 31)})
    assert _dates("다음 달 32일", now) == frozenset()

    # January 2027 starts on Friday, so its first calendar week is Mon Dec 28–Sun Jan 3.
    assert _dates("다음 달 첫째 주", now) == frozenset(
        {
            date(2026, 12, 28),
            date(2026, 12, 29),
            date(2026, 12, 30),
            date(2026, 12, 31),
            date(2027, 1, 1),
            date(2027, 1, 2),
            date(2027, 1, 3),
        }
    )
    assert _dates("다음 달 둘째 주 월요일", now) == frozenset({date(2027, 1, 4)})
    assert _dates("다음 달 셋째 주 금요일", now) == frozenset({date(2027, 1, 15)})


def test_duplicate_candidates_in_one_instruction_are_merged():
    now = datetime(2026, 12, 8, 9, 0, tzinfo=SEOUL)
    assert _dates("2026-12-09, 1일 뒤, 내일", now) == frozenset({date(2026, 12, 9)})


def test_amount_missing_is_skipped_for_payloads_without_amount_fields():
    now = datetime(2026, 12, 8, 9, 0, tzinfo=SEOUL)
    verdict = param_guard.evaluate_approval(
        kind="calendar.create",
        payload={"starts_at": "2027-01-01T10:00:00+09:00"},
        instruction="다음 달 첫째 주에 5만원 이하로 일정 잡아줘",
        now=now,
        mode="block",
    )

    assert verdict.allowed
    assert "amount_missing" not in verdict.codes()
    assert "amount" not in verdict.checked


def test_amount_missing_remains_for_an_amount_field_that_has_no_numeric_value():
    verdict = param_guard.evaluate_approval(
        kind="mcp.call",
        payload={"tool_name": "pay", "arguments": {"amount": None}},
        instruction="최대 5만원으로 결제해줘",
        mode="warn",
    )

    assert verdict.allowed
    assert "amount_missing" in verdict.codes()
    assert "amount" in verdict.checked


def test_amount_limit_still_blocks_when_an_amount_field_is_present():
    verdict = param_guard.evaluate_approval(
        kind="mcp.call",
        payload={"tool_name": "pay", "arguments": {"amount": 50_001}},
        instruction="최대 5만원으로 결제해줘",
        mode="block",
    )

    assert not verdict.allowed
    assert [issue.code for issue in verdict.violations] == ["amount_over_limit"]
