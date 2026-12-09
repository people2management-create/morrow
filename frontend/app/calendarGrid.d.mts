export type CalendarView = "month" | "week" | "day";
export type GoogleStatus = "connected" | "disconnected" | "error" | "loading";

export type CalendarEventLike = {
  id: string;
  title: string;
  starts_at: string;
  ends_at: string;
  notes: string;
  created_at?: string;
  source?: "local" | "google";
  read_only?: boolean;
};

export type CalendarCell = {
  key: string;
  year: number;
  month: number;
  day: number;
  weekday: number;
  inMonth: boolean;
  hour: number | null;
};

export type CalendarGrid = {
  view: CalendarView;
  anchorKey: string;
  startKey: string;
  endKey: string;
  cells: CalendarCell[];
  weeks: CalendarCell[][];
};

export type EventSpan = { startKey: string; endKey: string } | null;

export const SEOUL_OFFSET_MS: number;
export const SEOUL_OFFSET_LABEL: string;
export const WEEKDAY_LABELS: string[];
export const VIEWS: CalendarView[];
export const MAX_RANGE_DAYS: number;

export function dateKeyFromParts(year: number, month: number, day: number): string;
export function parseDateKey(key: string): { year: number; month: number; day: number };
export function dateKeyFromDate(date: Date | number): string | null;
export function todayKey(now?: Date): string;
export function addDays(key: string, days: number): string;
export function daysInMonth(year: number, month: number): number;
export function addMonths(key: string, months: number): string;
export function weekdayIndex(key: string): number;
export function weekdayLabel(key: string): string;
export function startOfWeek(key: string): string;
export function startOfMonth(key: string): string;
export function endOfMonth(key: string): string;
export function monthTitle(key: string): string;
export function viewTitle(view: CalendarView, key: string): string;
export function monthGrid(anchorKey: string): CalendarGrid;
export function weekGrid(anchorKey: string): CalendarGrid;
export function dayGrid(anchorKey: string): CalendarGrid;
export function gridForView(view: CalendarView, anchorKey: string): CalendarGrid;
export function seoulIso(key: string, hour?: number, minute?: number): string;
export function rangeForView(view: CalendarView, anchorKey: string): { start: string; end: string };
export function seoulDateKey(value: string): string | null;
export function seoulTimeLabel(value: string): string;
export function eventSpan(event: CalendarEventLike | null | undefined): EventSpan;
export function eventCoversDate(event: CalendarEventLike, key: string): boolean;
export function eventsForDate(events: CalendarEventLike[], key: string): CalendarEventLike[];
export function eventsByDateKey(events: CalendarEventLike[]): Map<string, CalendarEventLike[]>;
export function eventTimeLabel(event: CalendarEventLike): string;
export function eventTimeRangeLabel(event: CalendarEventLike): string;
export function canEditEvent(event: CalendarEventLike | null | undefined): boolean;
export function googleStatusChip(status: GoogleStatus): {
  label: string;
  tone: "ok" | "muted" | "error";
  canRetry: boolean;
};
export function eventsInRange(events: CalendarEventLike[], startIso: string, endIso: string): CalendarEventLike[];
export function toDateTimeLocal(value: string): string;
export function fromDateTimeLocal(value: string): string | null;
export function defaultEventTimes(key: string, hour?: number): { start: string; end: string };
