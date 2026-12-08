"""Parameter/condition guard evaluated just before an external action happens.

The guard is deliberately deterministic: it only compares what the user stated in
the current instruction (dates, clock times, amount caps, recipients) with the
arguments a tool is about to use. It never calls a model, never guesses, and it
does not inspect unrelated text. A hard contradiction blocks execution or approval
creation; a gap that may be harmless is reported as a warning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import config

DEFAULT_TIMEZONE = "Asia/Seoul"
_MAX_VALUE_CHARS = 60

_DATE_FIELDS = (
    "starts_at",
    "ends_at",
    "start_at",
    "end_at",
    "run_at",
    "scheduled_for",
    "datetime",
    "date",
    "event_date",
    "due_at",
    "deadline",
    "start",
    "end",
)
_AMOUNT_FIELDS = ("amount", "price", "total", "total_amount", "cost", "budget", "sum")
_RECIPIENT_FIELDS = (
    "to",
    "recipient",
    "recipients",
    "recipient_email",
    "to_email",
    "email",
    "cc",
    "bcc",
    "phone",
)
_NESTED_FIELDS = ("arguments", "args", "params", "parameters", "payload", "input", "body")

APPROVAL_KIND_TOOLS = {
    "calendar.create": "calendar_propose_event",
    "schedule.create": "create_schedule",
    "mcp.call": "mcp_call",
    "code.run": "run_code",
    "image.generate": "generate_image",
    "memory.propose": "save_memory_proposal",
}

# Tools whose effect stays inside the app (a note, a generated image) have no
# date/recipient/amount to compare, so checking them only produces audit noise.
_LOCAL_ONLY_TOOLS = frozenset({"memory.propose", "image.generate", "save_memory_proposal", "generate_image"})

_ISO_DATE = re.compile(r"(?<!\d)(?P<y>20\d{2})\s*[-./년]\s*(?P<m>\d{1,2})\s*[-./월]\s*(?P<d>\d{1,2})\s*일?")
_MONTH_DAY = re.compile(r"(?<!\d)(?P<m>\d{1,2})\s*월\s*(?P<d>\d{1,2})\s*일")
_SLASH_DATE = re.compile(r"(?<![\d/])(?P<m>\d{1,2})/(?P<d>\d{1,2})(?![\d/])")
_RELATIVE_DATE = re.compile(r"(?P<word>오늘|내일|모레|글피)")
_RELATIVE_OFFSET_DAYS = re.compile(r"(?<!\d)(?P<n>\d{1,4})\s*일\s*(?:뒤|후)")
_RELATIVE_OFFSET_WEEKS = re.compile(r"(?<!\d)(?P<n>\d{1,3})\s*주\s*(?:뒤|후)")
_MONTH_END = re.compile(
    r"(?P<prefix>다음|이번)\s*(?:달\s*)?(?:월말|말일|말)|(?<!달)(?<!달\s)(?:월말|말일)"
)
_NEXT_MONTH_DAY = re.compile(r"다음\s*달\s*(?P<day>\d{1,2})\s*일")
_NEXT_MONTH_WEEK = re.compile(
    r"다음\s*달\s*(?P<ordinal>첫째|첫번째|첫|둘째|두번째|둘|셋째|세번째|셋|넷째|네번째|넷|"
    r"다섯째|다섯번째|다섯|여섯째|여섯번째|여섯)\s*주"
    r"(?:\s*(?P<weekday>[월화수목금토일])(?:요일)?)?"
)
# "이번 주 화요일" / "다음 주 금요일" / "다다음 주 월요일". The week prefix is optional so a
# bare "화요일" also counts as the nearest upcoming occurrence. The trailing "요일" keeps
# the pattern from matching a month token such as the "월" in "3월".
_RELATIVE_WEEKDAY = re.compile(
    r"(?P<prefix>이번\s*주|금주|다음\s*주|차주|다다음\s*주|다음다음\s*주|그다음\s*주)?\s*"
    r"(?P<weekday>[월화수목금토일])\s*요일"
)
# "3월 2일 월요일" states the date already; the weekday must not add another candidate.
_DAY_NUMBER_BEFORE = re.compile(r"\d{1,2}\s*일\s*$")
_WEEKDAY_INDEX = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
_WEEK_PREFIX_OFFSET = {
    "이번주": 0,
    "금주": 0,
    "다음주": 1,
    "차주": 1,
    "다다음주": 2,
    "다음다음주": 2,
    "그다음주": 2,
}
_WEEK_ORDINALS = {
    "첫째": 1,
    "첫번째": 1,
    "첫": 1,
    "둘째": 2,
    "두번째": 2,
    "둘": 2,
    "셋째": 3,
    "세번째": 3,
    "셋": 3,
    "넷째": 4,
    "네번째": 4,
    "넷": 4,
    "다섯째": 5,
    "다섯번째": 5,
    "다섯": 5,
    "여섯째": 6,
    "여섯번째": 6,
    "여섯": 6,
}
_CLOCK_TIME = re.compile(r"(?<!\d)(?P<h>\d{1,2}):(?P<min>[0-5]\d)(?!\d)")
_HOUR_TIME = re.compile(
    r"(?P<ampm>오전|오후|아침|저녁|밤)?\s*(?P<h>\d{1,2})\s*시(?!간)(?:\s*(?P<min>\d{1,2})\s*분)?"
)
_AMOUNT_LIMIT = re.compile(
    r"(?<![\d/,])(?P<num>\d{1,3}(?:,\d{3})+|\d+)\s*(?P<unit>만\s*원|천\s*원|원)?\s*"
    r"(?P<bound>이하|이내|까지|미만|한도)"
)
_AMOUNT_MAX = re.compile(
    r"최대\s*(?<![\d/,])(?P<num>\d{1,3}(?:,\d{3})+|\d+)\s*(?P<unit>만\s*원|천\s*원|원)?"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RELATIVE_OFFSETS = {"오늘": 0, "내일": 1, "모레": 2, "글피": 3}


@dataclass(frozen=True)
class GuardIssue:
    code: str
    field_name: str
    message: str


@dataclass(frozen=True)
class GuardVerdict:
    allowed: bool
    violations: tuple[GuardIssue, ...] = field(default_factory=tuple)
    warnings: tuple[GuardIssue, ...] = field(default_factory=tuple)
    checked: tuple[str, ...] = field(default_factory=tuple)

    @property
    def reason(self) -> str:
        if self.violations:
            detail = " ".join(issue.message for issue in self.violations)
            return f"요청과 실행 값이 맞지 않아 진행하지 않았습니다. {detail}"
        return ""

    def codes(self) -> list[str]:
        return [issue.code for issue in (*self.violations, *self.warnings)]


@dataclass(frozen=True)
class _Constraint:
    dates: frozenset[date]
    times: frozenset[tuple[int, int]]
    hour_only: bool
    amount_cap: int | None
    emails: frozenset[str]
    # "5만 원 미만" is exclusive: the cap itself is already too much. "이하/까지/최대" are not.
    amount_cap_exclusive: bool = False

    @property
    def empty(self) -> bool:
        return not self.dates and not self.times and self.amount_cap is None and not self.emails


def _zone(name: str) -> timezone | ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _truncate(value: Any) -> str:
    text = str(value)
    return text if len(text) <= _MAX_VALUE_CHARS else text[:_MAX_VALUE_CHARS] + "…"


def _weekday_dates(text: str, today: date) -> set[date]:
    """Resolve Korean relative weekdays ("다음 주 화요일") against the base date's week.

    Weeks start on Monday, as Korean calendars are read. "이번 주 X" that already passed
    is also read as the coming X, because a user asking for a day of this week usually
    means the next time it arrives; both readings stay as candidates so the guard keeps
    only the readings a normal request can have.
    """
    found: set[date] = set()
    week_start = today - timedelta(days=today.weekday())
    next_month_weeks = tuple(_NEXT_MONTH_WEEK.finditer(text))
    for match in _RELATIVE_WEEKDAY.finditer(text):
        if any(week.start() <= match.start() and match.end() <= week.end() for week in next_month_weeks):
            continue
        prefix = re.sub(r"\s+", "", match.group("prefix") or "")
        if not prefix and _DAY_NUMBER_BEFORE.match(text[: match.start()]):
            continue
        weekday = _WEEKDAY_INDEX[match.group("weekday")]
        offset = _WEEK_PREFIX_OFFSET.get(prefix)
        if offset is None:
            nearest = today + timedelta(days=(weekday - today.weekday()) % 7)
            found.add(nearest)
            if nearest == today:
                # Asked on that very weekday, "화요일" more often means the next one.
                found.add(nearest + timedelta(days=7))
            continue
        target = week_start + timedelta(days=7 * offset + weekday)
        found.add(target)
        if offset == 0 and target < today:
            found.add(target + timedelta(days=7))
    return found


def _amount_value(number: str, unit: str | None) -> int:
    value = int(number.replace(",", ""))
    normalized = (unit or "").replace(" ", "")
    if normalized in {"만원", "만"}:
        return value * 10000
    if normalized in {"천원", "천"}:
        return value * 1000
    return value


def _next_month_start(today: date) -> date:
    if today.month == 12:
        return date(today.year + 1, 1, 1)
    return date(today.year, today.month + 1, 1)


def _month_end(year: int, month: int) -> date:
    if month == 12:
        return date(year + 1, 1, 1) - timedelta(days=1)
    return date(year, month + 1, 1) - timedelta(days=1)


def _next_month_week_dates(today: date, ordinal: int, weekday: str | None = None) -> set[date]:
    month_start = _next_month_start(today)
    month_end = _month_end(month_start.year, month_start.month)
    week_anchor = month_start + timedelta(days=7 * (ordinal - 1))
    monday = week_anchor - timedelta(days=week_anchor.weekday())
    sunday = monday + timedelta(days=6)
    if monday > month_end or sunday < month_start:
        return set()
    if weekday is not None:
        return {monday + timedelta(days=_WEEKDAY_INDEX[weekday])}
    return {monday + timedelta(days=offset) for offset in range(7)}


def extract_constraints(instruction: str | None, *, now: datetime | None = None, timezone_name: str = DEFAULT_TIMEZONE) -> _Constraint:
    """Read the explicit conditions a user stated; anything ambiguous is ignored."""
    if not instruction or not instruction.strip():
        return _Constraint(frozenset(), frozenset(), False, None, frozenset())
    text = instruction
    today = (now or datetime.now(timezone.utc)).astimezone(_zone(timezone_name)).date()

    dates: set[date] = set()
    dates |= _weekday_dates(text, today)
    for match in _RELATIVE_OFFSET_DAYS.finditer(text):
        try:
            dates.add(today + timedelta(days=int(match.group("n"))))
        except OverflowError:
            continue
    for match in _RELATIVE_OFFSET_WEEKS.finditer(text):
        try:
            dates.add(today + timedelta(weeks=int(match.group("n"))))
        except OverflowError:
            continue
    next_month_start = _next_month_start(today)
    for match in _MONTH_END.finditer(text):
        month_start = next_month_start if match.group("prefix") == "다음" else date(today.year, today.month, 1)
        dates.add(_month_end(month_start.year, month_start.month))
    for match in _NEXT_MONTH_DAY.finditer(text):
        try:
            dates.add(date(next_month_start.year, next_month_start.month, int(match.group("day"))))
        except ValueError:
            continue
    for match in _NEXT_MONTH_WEEK.finditer(text):
        ordinal = _WEEK_ORDINALS[match.group("ordinal")]
        dates.update(_next_month_week_dates(today, ordinal, match.group("weekday")))
    for match in _ISO_DATE.finditer(text):
        try:
            dates.add(date(int(match.group("y")), int(match.group("m")), int(match.group("d"))))
        except ValueError:
            continue
    for pattern in (_MONTH_DAY, _SLASH_DATE):
        for match in pattern.finditer(text):
            month, day = int(match.group("m")), int(match.group("d"))
            if not (1 <= month <= 12 and 1 <= day <= 31):
                continue
            for year in (today.year, today.year + 1):
                try:
                    candidate = date(year, month, day)
                except ValueError:
                    continue
                # Store the closest matching year for the month/day pair.
                if candidate < today - timedelta(days=180):
                    continue
                dates.add(candidate)
                break
    for match in _RELATIVE_DATE.finditer(text):
        dates.add(today + timedelta(days=_RELATIVE_OFFSETS[match.group("word")]))

    times: set[tuple[int, int]] = set()
    hour_only = True
    for match in _CLOCK_TIME.finditer(text):
        times.add((int(match.group("h")), int(match.group("min"))))
        hour_only = False
    for match in _HOUR_TIME.finditer(text):
        hour = int(match.group("h"))
        if not 0 <= hour <= 24:
            continue
        minute_group = match.group("min")
        minute = int(minute_group) if minute_group is not None else 0
        if minute > 59:
            continue
        if minute_group is not None:
            hour_only = False
        amp = match.group("ampm")
        if amp == "밤":
            # "밤 12시" is midnight (00:00), "밤 1~5시" is the small hours, "밤 9시" is 21:00.
            if hour in (0, 12, 24):
                candidates = {0}
            elif hour <= 5:
                candidates = {hour, hour + 12}
            else:
                candidates = {hour % 12 + 12}
        elif amp in {"오후", "저녁"}:
            candidates = {hour % 12 + 12}
        elif amp in {"오전", "아침"}:
            candidates = {hour % 12}
        else:
            # A bare hour may mean morning or afternoon; accept either reading.
            candidates = {hour % 24, hour % 12, hour % 12 + 12}
        for candidate in candidates:
            times.add((candidate, minute))

    amount_cap: int | None = None
    amount_cap_exclusive = False
    for pattern in (_AMOUNT_LIMIT, _AMOUNT_MAX):
        for match in pattern.finditer(text):
            groups = match.groupdict()
            unit = groups.get("unit")
            value = _amount_value(match.group("num"), unit)
            # A unit-less small number next to "까지" is a date or a count, not money.
            if unit is None and value < 1000:
                continue
            # The tightest stated limit wins; at equal values "미만" is the stricter reading.
            exclusive = groups.get("bound") == "미만"
            if amount_cap is None or value < amount_cap or (value == amount_cap and exclusive):
                amount_cap = value
                amount_cap_exclusive = exclusive

    emails = frozenset(match.group(0).lower() for match in _EMAIL.finditer(text))
    return _Constraint(
        frozenset(dates),
        frozenset(times),
        hour_only and bool(times),
        amount_cap,
        emails,
        amount_cap_exclusive,
    )


def _iter_fields(value: Any, field_name: str = "", depth: int = 0) -> Iterable[tuple[str, Any]]:
    if depth > 3:
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            path = f"{field_name}.{key_text}" if field_name else key_text
            lowered = key_text.lower()
            if lowered in _NESTED_FIELDS and isinstance(item, (Mapping, list)):
                yield from _iter_fields(item, path, depth + 1)
            elif isinstance(item, Mapping):
                yield from _iter_fields(item, path, depth + 1)
            else:
                yield path, item
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_fields(item, f"{field_name}[{index}]", depth + 1)


def _parse_payload_datetime(value: Any, timezone_name: str) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and len(value) >= 10:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=_zone(timezone_name))
    return parsed.astimezone(_zone(timezone_name))


def _numeric_amount(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d{1,3}(?:,\d{3})+|\d+)\s*(원)?\s*", value)
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def _recipient_values(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value.strip().lower()} if value.strip() else set()
    if isinstance(value, list):
        found: set[str] = set()
        for item in value:
            found |= _recipient_values(item)
        return found
    if isinstance(value, Mapping):
        found = set()
        for item in value.values():
            found |= _recipient_values(item)
        return found
    return set()


def evaluate_payload(
    payload: Mapping[str, Any] | None,
    instruction: str | None,
    *,
    tool_name: str = "",
    now: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
    mode: str | None = None,
) -> GuardVerdict:
    """Compare one payload with the conditions stated in the instruction."""
    selected_mode = (mode or config.tool_guard_mode()).strip().lower()
    if selected_mode == "off" or not instruction or not instruction.strip():
        return GuardVerdict(allowed=True)
    constraint = extract_constraints(instruction, now=now, timezone_name=timezone_name)
    if constraint.empty:
        return GuardVerdict(allowed=True)
    if not isinstance(payload, Mapping):
        return GuardVerdict(allowed=True)

    fields = list(_iter_fields(payload))
    violations: list[GuardIssue] = []
    warnings: list[GuardIssue] = []
    checked: list[str] = []

    payload_dates: list[tuple[str, datetime]] = []
    amounts: list[tuple[str, int]] = []
    amount_fields_present = False
    recipients: list[tuple[str, set[str]]] = []
    for path, value in fields:
        leaf = path.rsplit(".", 1)[-1].split("[", 1)[0].lower()
        if leaf in _DATE_FIELDS:
            parsed = _parse_payload_datetime(value, timezone_name)
            if parsed is not None:
                payload_dates.append((path, parsed))
        if leaf in _AMOUNT_FIELDS:
            amount_fields_present = True
            amount = _numeric_amount(value)
            if amount is not None:
                amounts.append((path, amount))
        if leaf in _RECIPIENT_FIELDS:
            found = _recipient_values(value)
            if found:
                recipients.append((path, found))

    if constraint.dates:
        checked.append("date")
        if not payload_dates:
            warnings.append(
                GuardIssue(
                    "date_missing",
                    "date",
                    "요청에 날짜가 있지만 호출 값에서 날짜를 찾지 못했습니다." if not constraint.times
                    else "요청에 날짜·시각이 있지만 호출 값에서 날짜를 찾지 못했습니다.",
                )
            )
        elif not any(parsed.date() in constraint.dates for _, parsed in payload_dates):
            path, parsed = payload_dates[0]
            violations.append(
                GuardIssue(
                    "date_mismatch",
                    path,
                    f"요청한 날짜는 {_format_dates(constraint.dates)}인데 호출 값의 날짜는 {parsed.date().isoformat()}입니다.",
                )
            )

    if constraint.times:
        checked.append("time")
        if not payload_dates and not constraint.dates:
            warnings.append(GuardIssue("time_missing", "time", "요청에 시각이 있지만 호출 값에서 시각을 찾지 못했습니다."))
        if payload_dates:
            def matches(parsed: datetime) -> bool:
                if constraint.hour_only:
                    return any(parsed.hour == hour for hour, _minute in constraint.times)
                return (parsed.hour, parsed.minute) in constraint.times

            if not any(matches(parsed) for _, parsed in payload_dates):
                path, parsed = payload_dates[0]
                violations.append(
                    GuardIssue(
                        "time_mismatch",
                        path,
                        f"요청한 시각은 {_format_times(constraint.times)}인데 호출 값의 시각은 {parsed.strftime('%H:%M')}입니다.",
                    )
                )

    if constraint.amount_cap is not None and amount_fields_present:
        checked.append("amount")
        if not amounts:
            warnings.append(
                GuardIssue("amount_missing", "amount", "요청에 금액 조건이 있지만 호출 값에서 금액을 찾지 못했습니다.")
            )
        for path, amount in amounts:
            over = amount > constraint.amount_cap or (
                constraint.amount_cap_exclusive and amount == constraint.amount_cap
            )
            if over:
                limit = f"{constraint.amount_cap:,}원" + (" 미만" if constraint.amount_cap_exclusive else "")
                violations.append(
                    GuardIssue(
                        "amount_over_limit",
                        path,
                        f"요청한 한도는 {limit}인데 호출 금액은 {amount:,}원입니다.",
                    )
                )
                break

    if constraint.emails:
        checked.append("recipient")
        payload_emails = {email for _path, values in recipients for email in values if "@" in email}
        if not payload_emails:
            warnings.append(
                GuardIssue("recipient_missing", "recipient", "요청에 수신자가 있지만 호출 값에서 수신자를 찾지 못했습니다.")
            )
        elif not (payload_emails & constraint.emails):
            violations.append(
                GuardIssue(
                    "recipient_mismatch",
                    "recipient",
                    f"요청한 수신자는 {', '.join(sorted(constraint.emails))}인데 호출 수신자는 {', '.join(sorted(payload_emails))}입니다.",
                )
            )

    if selected_mode == "warn":
        warnings = [*warnings, *(GuardIssue(issue.code, issue.field_name, issue.message) for issue in violations)]
        violations = []
    return GuardVerdict(allowed=not violations, violations=tuple(violations), warnings=tuple(warnings), checked=tuple(checked))


def _format_dates(dates: frozenset[date]) -> str:
    return ", ".join(sorted(item.isoformat() for item in dates))


def _format_times(times: frozenset[tuple[int, int]]) -> str:
    return ", ".join(f"{hour:02d}:{minute:02d}" for hour, minute in sorted(times))


def evaluate_call(
    *,
    tool_name: str,
    args: Mapping[str, Any] | None,
    instruction: str | None,
    now: datetime | None = None,
    mode: str | None = None,
) -> GuardVerdict:
    """Guard one tool call that may change something outside the app."""
    if tool_name in _LOCAL_ONLY_TOOLS:
        return GuardVerdict(allowed=True)
    return evaluate_payload(args, instruction, tool_name=tool_name, now=now, mode=mode)


def evaluate_approval(
    *,
    kind: str,
    payload: Mapping[str, Any] | None,
    instruction: str | None,
    now: datetime | None = None,
    mode: str | None = None,
) -> GuardVerdict:
    """Guard an approval payload right before the pending request is stored."""
    if kind in _LOCAL_ONLY_TOOLS:
        return GuardVerdict(allowed=True)
    return evaluate_payload(
        payload,
        instruction,
        tool_name=APPROVAL_KIND_TOOLS.get(kind, kind),
        now=now,
        mode=mode,
    )
