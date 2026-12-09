// Pure date/grid helpers for the D11 calendar tab (month / week / day).
//
// Korea has no daylight saving time, so every wall clock is a fixed +09:00 offset from
// UTC. Working on civil dates through Date.UTC keeps the arithmetic independent of the
// server or browser timezone, which is what the tests pin down.

export const SEOUL_OFFSET_MS = 9 * 60 * 60 * 1000;
export const SEOUL_OFFSET_LABEL = "+09:00";
export const WEEKDAY_LABELS = ["월", "화", "수", "목", "금", "토", "일"];
export const VIEWS = ["month", "week", "day"];
export const MAX_RANGE_DAYS = 90;

const MS_PER_DAY = 24 * 60 * 60 * 1000;
const DATE_KEY = /^(\d{4})-(\d{2})-(\d{2})$/;

function pad2(value) {
  return String(value).padStart(2, "0");
}

export function dateKeyFromParts(year, month, day) {
  return `${String(year).padStart(4, "0")}-${pad2(month)}-${pad2(day)}`;
}

export function parseDateKey(key) {
  const match = DATE_KEY.exec(String(key ?? ""));
  if (!match) throw new Error(`날짜 형식이 올바르지 않습니다: ${key}`);
  const [, year, month, day] = match;
  return { year: Number(year), month: Number(month), day: Number(day) };
}

function utcMs(key) {
  const { year, month, day } = parseDateKey(key);
  return Date.UTC(year, month - 1, day);
}

function keyFromUtcMs(ms) {
  const shifted = new Date(ms);
  return dateKeyFromParts(shifted.getUTCFullYear(), shifted.getUTCMonth() + 1, shifted.getUTCDate());
}

export function dateKeyFromDate(date) {
  const ms = date instanceof Date ? date.getTime() : Number(date);
  if (!Number.isFinite(ms)) return null;
  return keyFromUtcMs(ms + SEOUL_OFFSET_MS);
}

export function todayKey(now = new Date()) {
  return dateKeyFromDate(now);
}

export function addDays(key, days) {
  return keyFromUtcMs(utcMs(key) + days * MS_PER_DAY);
}

export function daysInMonth(year, month) {
  return new Date(Date.UTC(year, month, 0)).getUTCDate();
}

export function addMonths(key, months) {
  const { year, month, day } = parseDateKey(key);
  const index = year * 12 + (month - 1) + months;
  const targetYear = Math.floor(index / 12);
  const targetMonth = (index % 12) + 1;
  return dateKeyFromParts(targetYear, targetMonth, Math.min(day, daysInMonth(targetYear, targetMonth)));
}

// 0 = Monday … 6 = Sunday. The calendar always starts its weeks on Monday.
export function weekdayIndex(key) {
  return (new Date(utcMs(key)).getUTCDay() + 6) % 7;
}

export function weekdayLabel(key) {
  return WEEKDAY_LABELS[weekdayIndex(key)];
}

export function startOfWeek(key) {
  return addDays(key, -weekdayIndex(key));
}

export function startOfMonth(key) {
  const { year, month } = parseDateKey(key);
  return dateKeyFromParts(year, month, 1);
}

export function endOfMonth(key) {
  const { year, month } = parseDateKey(key);
  return dateKeyFromParts(year, month, daysInMonth(year, month));
}

export function monthTitle(key) {
  const { year, month } = parseDateKey(key);
  return `${year}년 ${month}월`;
}

export function viewTitle(view, key) {
  if (view === "month") return monthTitle(key);
  const { month, day } = parseDateKey(key);
  if (view === "week") {
    const start = startOfWeek(key);
    const end = addDays(start, 6);
    const a = parseDateKey(start);
    const b = parseDateKey(end);
    if (a.month === b.month) return `${a.year}년 ${a.month}월 ${a.day}일–${b.day}일`;
    return `${a.month}월 ${a.day}일 – ${b.month}월 ${b.day}일`;
  }
  return `${month}월 ${day}일 (${weekdayLabel(key)})`;
}

function dayCells(fromKey, count, inMonthOf) {
  const cells = [];
  for (let index = 0; index < count; index += 1) {
    const key = addDays(fromKey, index);
    const { year, month, day } = parseDateKey(key);
    const inMonth = inMonthOf ? month === parseDateKey(inMonthOf).month : true;
    cells.push({ key, year, month, day, weekday: weekdayIndex(key), inMonth, hour: null });
  }
  return cells;
}

function toWeeks(cells) {
  const weeks = [];
  for (let index = 0; index < cells.length; index += 7) weeks.push(cells.slice(index, index + 7));
  return weeks;
}

export function monthGrid(anchorKey) {
  const first = startOfMonth(anchorKey);
  const last = endOfMonth(anchorKey);
  const startKey = startOfWeek(first);
  const endKey = addDays(startOfWeek(last), 6);
  const count = Math.round((utcMs(endKey) - utcMs(startKey)) / MS_PER_DAY) + 1;
  const cells = dayCells(startKey, count, first);
  return { view: "month", anchorKey, startKey, endKey, cells, weeks: toWeeks(cells) };
}

export function weekGrid(anchorKey) {
  const startKey = startOfWeek(anchorKey);
  const cells = dayCells(startKey, 7);
  return { view: "week", anchorKey, startKey, endKey: addDays(startKey, 6), cells, weeks: [cells] };
}

export function dayGrid(anchorKey) {
  const cells = [];
  for (let hour = 0; hour < 24; hour += 1) {
    const { year, month, day } = parseDateKey(anchorKey);
    cells.push({ key: anchorKey, year, month, day, weekday: weekdayIndex(anchorKey), inMonth: true, hour });
  }
  return { view: "day", anchorKey, startKey: anchorKey, endKey: anchorKey, cells, weeks: [cells] };
}

export function gridForView(view, anchorKey) {
  if (view === "week") return weekGrid(anchorKey);
  if (view === "day") return dayGrid(anchorKey);
  return monthGrid(anchorKey);
}

export function seoulIso(key, hour = 0, minute = 0) {
  const { year, month, day } = parseDateKey(key);
  return `${dateKeyFromParts(year, month, day)}T${pad2(hour)}:${pad2(minute)}:00${SEOUL_OFFSET_LABEL}`;
}

// Half-open window [start, end) that covers exactly what the view shows.
export function rangeForView(view, anchorKey) {
  const grid = gridForView(view, anchorKey);
  return { start: seoulIso(grid.startKey), end: seoulIso(addDays(grid.endKey, 1)) };
}

export function seoulDateKey(value) {
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return null;
  return dateKeyFromDate(ms);
}

export function seoulTimeLabel(value) {
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return "";
  const shifted = new Date(ms + SEOUL_OFFSET_MS);
  return `${pad2(shifted.getUTCHours())}:${pad2(shifted.getUTCMinutes())}`;
}

// First and last Seoul day an event touches; the end is exclusive, so 23:00–01:00
// occupies two days and an all-day event occupies its start day only.
export function eventSpan(event) {
  if (!event) return null;
  const startKey = seoulDateKey(event.starts_at);
  const endMs = Date.parse(event.ends_at);
  if (!startKey || !Number.isFinite(endMs)) return null;
  const endKey = seoulDateKey(new Date(endMs - 1).toISOString());
  if (!endKey || endKey < startKey) return { startKey, endKey: startKey };
  return { startKey, endKey };
}

export function eventCoversDate(event, key) {
  const span = eventSpan(event);
  return Boolean(span && span.startKey <= key && key <= span.endKey);
}

export function eventsForDate(events, key) {
  const list = Array.isArray(events) ? events : [];
  return list
    .filter((event) => eventCoversDate(event, key))
    .sort((a, b) => String(a.starts_at).localeCompare(String(b.starts_at)) || String(a.title).localeCompare(String(b.title)));
}

export function eventsByDateKey(events) {
  const map = new Map();
  for (const event of Array.isArray(events) ? events : []) {
    const span = eventSpan(event);
    if (!span) continue;
    for (let key = span.startKey; key <= span.endKey; key = addDays(key, 1)) {
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(event);
    }
  }
  for (const list of map.values()) {
    list.sort((a, b) => String(a.starts_at).localeCompare(String(b.starts_at)) || String(a.title).localeCompare(String(b.title)));
  }
  return map;
}

export function eventTimeLabel(event) {
  const span = eventSpan(event);
  if (!span) return "";
  const startLabel = seoulTimeLabel(event.starts_at);
  if (span.startKey !== span.endKey) return `${startLabel}~`;
  if (startLabel === "00:00" && seoulTimeLabel(event.ends_at) === "00:00") return "종일";
  return startLabel;
}

export function eventTimeRangeLabel(event) {
  const span = eventSpan(event);
  if (!span) return "";
  const startLabel = seoulTimeLabel(event.starts_at);
  const endLabel = seoulTimeLabel(event.ends_at);
  if (span.startKey === span.endKey && startLabel === "00:00" && endLabel === "00:00") return "종일";
  const { month, day } = parseDateKey(span.startKey);
  const head = `${month}월 ${day}일 (${weekdayLabel(span.startKey)}) ${startLabel}`;
  if (span.startKey === span.endKey) return `${head}–${endLabel}`;
  const last = parseDateKey(span.endKey);
  return `${head} – ${last.month}월 ${last.day}일 (${weekdayLabel(span.endKey)}) ${endLabel}`;
}

export function canEditEvent(event) {
  return Boolean(event) && event.source !== "google";
}

export function googleStatusChip(status) {
  if (status === "connected") return { label: "Google 연결됨", tone: "ok", canRetry: false };
  if (status === "error") return { label: "Google 불러오기 실패", tone: "error", canRetry: true };
  if (status === "loading") return { label: "Google 확인 중", tone: "muted", canRetry: false };
  return { label: "Google 미연결", tone: "muted", canRetry: false };
}

export function eventsInRange(events, startIso, endIso) {
  const startMs = Date.parse(startIso);
  const endMs = Date.parse(endIso);
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) return [];
  return (Array.isArray(events) ? events : []).filter((event) => {
    const eventStart = Date.parse(event.starts_at);
    const eventEnd = Date.parse(event.ends_at);
    if (!Number.isFinite(eventStart) || !Number.isFinite(eventEnd)) return false;
    return eventStart < endMs && eventEnd > startMs;
  });
}

// `datetime-local` value ("YYYY-MM-DDTHH:mm") in Seoul, used by the edit form.
export function toDateTimeLocal(value) {
  const key = seoulDateKey(value);
  if (!key) return "";
  return `${key}T${seoulTimeLabel(value)}`;
}

export function fromDateTimeLocal(value) {
  if (!value) return null;
  return `${value}:00${SEOUL_OFFSET_LABEL}`;
}

export function defaultEventTimes(key, hour = 9) {
  const clamped = Math.max(0, Math.min(22, Number.isFinite(hour) ? hour : 9));
  return {
    start: `${key}T${pad2(clamped)}:00`,
    end: `${key}T${pad2(clamped + 1)}:00`,
  };
}
