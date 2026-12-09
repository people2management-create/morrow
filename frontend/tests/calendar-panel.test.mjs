import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  addMonths,
  canEditEvent,
  defaultEventTimes,
  eventCoversDate,
  eventSpan,
  eventTimeLabel,
  eventsByDateKey,
  eventsForDate,
  eventsInRange,
  fromDateTimeLocal,
  googleStatusChip,
  gridForView,
  monthGrid,
  monthTitle,
  rangeForView,
  toDateTimeLocal,
  viewTitle,
  weekdayIndex,
  weekGrid,
  dayGrid,
} from "../app/calendarGrid.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const componentSource = fs.readFileSync(path.join(here, "..", "app", "CalendarPanel.tsx"), "utf8");
const dayKeys = (cells) => cells.map((cell) => cell.key);

test("월 격자는 월요일에서 시작하고 월말·연말을 넘어간다", () => {
  const grid = monthGrid("2026-12-09");
  assert.equal(grid.view, "month");
  assert.equal(grid.weeks.length, 5);
  assert.equal(grid.cells.length, 35);
  assert.equal(grid.startKey, "2026-11-30"); // Monday
  assert.equal(grid.endKey, "2027-01-03"); // Sunday
  assert.equal(weekdayIndex(grid.startKey), 0);
  assert.ok(grid.weeks.every((week) => week.length === 7 && weekdayIndex(week[0].key) === 0));
  assert.equal(grid.cells.filter((cell) => cell.inMonth).length, 31);
  assert.equal(grid.cells[0].inMonth, false);
  assert.equal(monthTitle("2026-12-09"), "2026년 12월");
});

test("윤년 2월과 평년 2월의 날짜 계산이 맞다", () => {
  const leap = monthGrid("2028-02-10");
  assert.equal(leap.cells.filter((cell) => cell.inMonth).length, 29);
  assert.equal(leap.startKey, "2028-01-31");
  assert.equal(leap.endKey, "2028-03-05");
  assert.ok(dayKeys(leap.cells).includes("2028-02-29"));

  const common = monthGrid("2027-02-10");
  assert.equal(common.cells.filter((cell) => cell.inMonth).length, 28);
  assert.ok(!dayKeys(common.cells).includes("2027-02-29"));
  // 2027-02-01 is a Monday, so its grid starts on the 1st.
  assert.equal(common.startKey, "2027-02-01");

  assert.equal(addMonths("2026-01-31", 1), "2026-02-28");
  assert.equal(addMonths("2028-01-31", 1), "2028-02-29");
  assert.equal(addMonths("2026-12-09", 1), "2027-01-09");
  assert.equal(addMonths("2026-01-09", -1), "2025-12-09");
});

test("주·일 격자는 월요일 시작과 24시간을 지킨다", () => {
  const week = weekGrid("2026-12-09"); // Wednesday
  assert.equal(dayKeys(week.cells).join(","), "2026-12-07,2026-12-08,2026-12-09,2026-12-10,2026-12-11,2026-12-12,2026-12-13");
  assert.ok(week.cells.every((cell) => cell.inMonth));
  assert.deepEqual(
    week.cells.map((cell) => weekdayIndex(cell.key)),
    [0, 1, 2, 3, 4, 5, 6],
  );

  const day = dayGrid("2026-12-09");
  assert.equal(day.cells.length, 24);
  assert.deepEqual(
    day.cells.map((cell) => cell.hour),
    Array.from({ length: 24 }, (_, hour) => hour),
  );
  assert.ok(day.cells.every((cell) => cell.key === "2026-12-09"));
});

test("조회 범위는 화면에 보이는 날짜를 덮고 90일을 넘지 않는다", () => {
  const month = rangeForView("month", "2026-12-09");
  assert.equal(month.start, "2026-11-30T00:00:00+09:00");
  assert.equal(month.end, "2027-01-04T00:00:00+09:00");

  const week = rangeForView("week", "2026-12-09");
  assert.equal(week.start, "2026-12-07T00:00:00+09:00");
  assert.equal(week.end, "2026-12-14T00:00:00+09:00");

  const day = rangeForView("day", "2026-12-09");
  assert.equal(day.start, "2026-12-09T00:00:00+09:00");
  assert.equal(day.end, "2026-12-10T00:00:00+09:00");

  for (const view of ["month", "week", "day"]) {
    for (const anchor of ["2026-01-01", "2026-12-31", "2028-02-29", "2027-03-01"]) {
      const range = rangeForView(view, anchor);
      const days = (Date.parse(range.end) - Date.parse(range.start)) / 86_400_000;
      assert.ok(days > 0 && days <= 90, `${view} ${anchor} 범위가 ${days}일`);
      assert.ok(range.start.includes("+09:00") && range.end.includes("+09:00"));
      assert.equal(gridForView(view, anchor).cells.length > 0, true);
    }
  }
});

test("일정이 하나도 없어도 격자는 그대로 만들어진다", () => {
  const grid = monthGrid("2026-12-09");
  const byDay = eventsByDateKey([]);
  assert.equal(byDay.size, 0);
  assert.deepEqual(eventsForDate([], "2026-12-09"), []);
  // Every visible day exists as a cell even when the API returned nothing at all.
  assert.equal(grid.cells.length, 35);
  assert.deepEqual(
    grid.cells.map((cell) => eventsForDate([], cell.key).length),
    grid.cells.map(() => 0),
  );
});

test("여러 날에 걸친 일정과 자정 경계를 서울 날짜로 배치한다", () => {
  const overnight = {
    id: "e1",
    title: "야간 작업",
    source: "local",
    starts_at: "2026-12-09T23:00:00+09:00",
    ends_at: "2026-12-10T01:00:00+09:00",
  };
  assert.deepEqual(eventSpan(overnight), { startKey: "2026-12-09", endKey: "2026-12-10" });
  assert.equal(eventCoversDate(overnight, "2026-12-09"), true);
  assert.equal(eventCoversDate(overnight, "2026-12-10"), true);
  assert.equal(eventCoversDate(overnight, "2026-12-11"), false);
  assert.equal(eventTimeLabel(overnight), "23:00~");

  // 15:00 UTC is midnight in Seoul, so a UTC-stored event belongs to the next day.
  const utcStored = {
    id: "e2",
    title: "자정 시작",
    source: "local",
    starts_at: "2026-12-09T15:00:00+00:00",
    ends_at: "2026-12-09T16:00:00+00:00",
  };
  assert.deepEqual(eventSpan(utcStored), { startKey: "2026-12-10", endKey: "2026-12-10" });
  assert.equal(eventTimeLabel(utcStored), "00:00");

  const allDay = {
    id: "e3",
    title: "종일 휴가",
    source: "google",
    read_only: true,
    starts_at: "2026-12-24T00:00:00+09:00",
    ends_at: "2026-12-25T00:00:00+09:00",
  };
  assert.deepEqual(eventSpan(allDay), { startKey: "2026-12-24", endKey: "2026-12-24" });
  assert.equal(eventTimeLabel(allDay), "종일");

  const byDay = eventsByDateKey([overnight, utcStored, allDay]);
  assert.deepEqual(byDay.get("2026-12-09").map((event) => event.id), ["e1"]);
  // Sorted by start time: midnight (e2) comes before the overnight event's 23:00 start.
  assert.deepEqual(byDay.get("2026-12-10").map((event) => event.id), ["e2", "e1"]);
  assert.deepEqual(byDay.get("2026-12-24").map((event) => event.id), ["e3"]);
  assert.equal(byDay.get("2026-12-25"), undefined);
});

test("범위 밖 일정은 목록에서 빠지고 겹치는 일정만 남는다", () => {
  const events = [
    { id: "a", title: "이전", starts_at: "2026-11-01T09:00:00+09:00", ends_at: "2026-11-01T10:00:00+09:00" },
    { id: "b", title: "겹침", starts_at: "2026-11-30T23:00:00+09:00", ends_at: "2026-12-01T01:00:00+09:00" },
    { id: "c", title: "안", starts_at: "2026-12-09T09:00:00+09:00", ends_at: "2026-12-09T10:00:00+09:00" },
    { id: "d", title: "이후", starts_at: "2027-01-10T09:00:00+09:00", ends_at: "2027-01-10T10:00:00+09:00" },
  ];
  const range = rangeForView("month", "2026-12-09");
  assert.deepEqual(eventsInRange(events, range.start, range.end).map((event) => event.id), ["b", "c"]);
});

test("Google 일정은 읽기 전용이고 상태 칩은 세 가지 연결 상태를 구분한다", () => {
  assert.equal(canEditEvent({ id: "1", title: "내 일정", source: "local", starts_at: "", ends_at: "" }), true);
  assert.equal(canEditEvent({ id: "2", title: "Google", source: "google", starts_at: "", ends_at: "" }), false);

  assert.equal(googleStatusChip("connected").label, "Google 연결됨");
  assert.equal(googleStatusChip("connected").tone, "ok");
  assert.equal(googleStatusChip("disconnected").label, "Google 미연결");
  assert.equal(googleStatusChip("error").label, "Google 불러오기 실패");
  assert.equal(googleStatusChip("error").canRetry, true);
  assert.equal(googleStatusChip("loading").tone, "muted");
});

test("만들기 폼은 서울 시간 문자열과 datetime-local 값을 서로 바꾼다", () => {
  const times = defaultEventTimes("2026-12-09", 14);
  assert.deepEqual(times, { start: "2026-12-09T14:00", end: "2026-12-09T15:00" });
  assert.equal(fromDateTimeLocal(times.start), "2026-12-09T14:00:00+09:00");
  assert.equal(fromDateTimeLocal(""), null);

  const stored = "2026-12-09T15:30:00+00:00"; // 00:30 next day in Seoul
  assert.equal(toDateTimeLocal(stored), "2026-12-10T00:30");
  assert.equal(viewTitle("day", "2026-12-09"), "12월 9일 (수)");
  assert.equal(viewTitle("week", "2026-12-09"), "2026년 12월 7일–13일");
});

test("일정 탭은 전체 화면 Google 연결 게이트 없이 로컬 격자를 먼저 그린다", () => {
  assert.ok(!componentSource.includes("Google Calendar를 연결하세요"), "전체 화면 연결 게이트 문구가 남아 있으면 안 된다");
  assert.ok(componentSource.includes("ce-grid"), "빈 상태에서도 격자를 항상 그려야 한다");
  assert.ok(componentSource.includes('data-readonly="true"'), "Google 일정은 읽기 전용으로 표시해야 한다");
  assert.ok(componentSource.includes("window.confirm"), "삭제 전에는 확인을 받아야 한다");
  assert.ok(componentSource.includes("Google에 만들기"), "Google 생성은 기존 제안 흐름으로 보내야 한다");
  assert.ok(componentSource.includes("/api/calendar/local/events"), "자체 일정 API를 사용해야 한다");
  assert.ok(componentSource.includes("/api/calendar/combined"), "결합 조회 API를 사용해야 한다");
  assert.ok(componentSource.includes("/api/calendar/proposals"), "Google 생성은 제안 API를 사용해야 한다");
  assert.ok(componentSource.includes("일정을 불러오지 못했습니다"), "로딩 실패 시 화면을 유지하며 알려야 한다");
});
