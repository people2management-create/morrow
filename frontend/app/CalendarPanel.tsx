"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { api, type Approval, type Integration } from "@/lib/api";
import "./calendar.css";
import {
  WEEKDAY_LABELS,
  addDays,
  addMonths,
  canEditEvent,
  defaultEventTimes,
  eventTimeLabel,
  eventTimeRangeLabel,
  eventsByDateKey,
  eventsInRange,
  fromDateTimeLocal,
  googleStatusChip,
  gridForView,
  rangeForView,
  seoulTimeLabel,
  toDateTimeLocal,
  todayKey,
  viewTitle,
  type CalendarEventLike,
  type CalendarView,
  type GoogleStatus,
} from "./calendarGrid.mjs";

/** What the local list and the combined endpoint return; Google items are read-only. */
type CalendarItem = CalendarEventLike & { source: "local" | "google" };
type CombinedResponse = { local: CalendarItem[]; google: CalendarItem[]; google_status: GoogleStatus };
type EventForm = { id: string | null; title: string; start: string; end: string; notes: string };

const LOCAL_TIMEOUT_MS = 8_000;
const COMBINED_TIMEOUT_MS = 12_000;
const VIEW_LABELS: Record<CalendarView, string> = { month: "월", week: "주", day: "일" };
const APPROVAL_LABELS: Record<string, string> = {
  pending: "승인 대기",
  processing: "처리 중",
  approved: "승인됨",
  rejected: "거절됨",
  failed: "실패",
  expired: "만료",
};

/** Bound every request so a stalled server cannot leave the tab spinning. */
function withTimeout<T>(promise: Promise<T>, timeoutMs: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error("시간이 초과됐습니다.")), timeoutMs);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        window.clearTimeout(timer);
        reject(error);
      },
    );
  });
}

function isCalendarApproval(item: Approval): boolean {
  return item.kind.startsWith("calendar.") && ["pending", "processing", "failed", "expired", "approved", "rejected"].includes(item.status);
}

function rangeQuery(view: CalendarView, anchor: string): string {
  const range = rangeForView(view, anchor);
  return `start=${encodeURIComponent(range.start)}&end=${encodeURIComponent(range.end)}`;
}

function EventChip({ event, onSelect }: { event: CalendarEventLike; onSelect: (event: CalendarEventLike) => void }) {
  const body = (
    <>
      <span className="ce-event-time">{event.source === "google" ? "G " : ""}{eventTimeLabel(event)}</span>
      <span className="ce-event-title">{event.title}</span>
    </>
  );
  if (!canEditEvent(event)) {
    return (
      <div className="ce-event ce-event-google" data-readonly="true" title="Google 일정 · 읽기 전용">
        {body}
      </div>
    );
  }
  return (
    <button type="button" className="ce-event ce-event-local" data-readonly="false" title="클릭해 수정하거나 삭제합니다" onClick={(clickEvent) => { clickEvent.stopPropagation(); onSelect(event); }}>
      {body}
    </button>
  );
}

export default function CalendarPanel() {
  const [view, setView] = useState<CalendarView>("month");
  const [anchor, setAnchor] = useState<string>(() => todayKey() ?? "2026-01-01");
  const [localEvents, setLocalEvents] = useState<CalendarItem[]>([]);
  const [googleEvents, setGoogleEvents] = useState<CalendarItem[]>([]);
  const [googleStatus, setGoogleStatus] = useState<GoogleStatus>("loading");
  const [googleConfigured, setGoogleConfigured] = useState(false);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [form, setForm] = useState<EventForm | null>(null);
  const [formError, setFormError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const loadId = useRef(0);

  const grid = useMemo(() => gridForView(view, anchor), [view, anchor]);
  const range = useMemo(() => rangeForView(view, anchor), [view, anchor]);
  const rangeStart = range.start;
  const rangeEnd = range.end;
  const allEvents = useMemo(() => [...localEvents, ...googleEvents], [localEvents, googleEvents]);
  const eventsByDay = useMemo(() => eventsByDateKey(allEvents), [allEvents]);
  const agenda = useMemo(() => eventsInRange(allEvents, rangeStart, rangeEnd), [allEvents, rangeStart, rangeEnd]);
  const chip = googleStatusChip(googleStatus);
  const today = todayKey();

  const load = useCallback(async () => {
    const requestId = loadId.current + 1;
    loadId.current = requestId;
    const stale = () => loadId.current !== requestId;
    setLoading(true);

    // 1) Local events first: they need no Google round trip, so the grid fills immediately.
    try {
      const local = await withTimeout(
        api<CalendarItem[]>(`/api/calendar/local/events?${rangeQuery(view, anchor)}`),
        LOCAL_TIMEOUT_MS,
      );
      if (stale()) return;
      setLocalEvents(local);
      setLoadError("");
    } catch {
      if (stale()) return;
      setLoadError("일정을 불러오지 못했습니다.");
    } finally {
      if (!stale()) setLoading(false);
    }

    // 2) Then the combined view, whose Google half is capped server-side and may fail alone.
    try {
      const combined = await withTimeout(
        api<CombinedResponse>(`/api/calendar/combined?${rangeQuery(view, anchor)}`),
        COMBINED_TIMEOUT_MS,
      );
      if (stale()) return;
      setLocalEvents(combined.local);
      setGoogleEvents(combined.google);
      setGoogleStatus(combined.google_status);
      setLoadError("");
    } catch {
      if (stale()) return;
      setGoogleStatus("error");
    }

    // 3) Approval queue and Google account state are secondary; failing them keeps the grid.
    try {
      const [integrations, approvalItems] = await Promise.all([
        api<Integration[]>("/api/integrations"),
        api<Approval[]>("/api/approvals"),
      ]);
      if (stale()) return;
      const google = integrations.find((item) => item.provider === "google-calendar");
      setGoogleConfigured(Boolean(google?.configured));
      setApprovals(approvalItems.filter(isCalendarApproval));
    } catch {
      if (stale()) return;
      setGoogleConfigured(false);
    }
  }, [anchor, view]);

  useEffect(() => {
    void load();
  }, [load]);

  function step(direction: number) {
    setAnchor((current) =>
      view === "month" ? addMonths(current, direction) : addDays(current, direction * (view === "week" ? 7 : 1)),
    );
  }

  function openCreate(key: string, hour?: number) {
    const times = defaultEventTimes(key, typeof hour === "number" ? hour : 9);
    setForm({ id: null, title: "", start: times.start, end: times.end, notes: "" });
    setFormError("");
    setNotice("");
  }

  function openEdit(event: CalendarEventLike) {
    if (!canEditEvent(event)) {
      setNotice("Google 일정은 읽기 전용이라 이 화면에서 수정할 수 없습니다.");
      return;
    }
    setForm({
      id: event.id,
      title: event.title,
      start: toDateTimeLocal(event.starts_at),
      end: toDateTimeLocal(event.ends_at),
      notes: event.notes || "",
    });
    setFormError("");
    setNotice("");
  }

  async function saveEvent(submitEvent: FormEvent) {
    submitEvent.preventDefault();
    if (!form) return;
    const starts_at = fromDateTimeLocal(form.start);
    const ends_at = fromDateTimeLocal(form.end);
    if (!form.title.trim() || !starts_at || !ends_at) {
      setFormError("일정 이름과 시작·종료 시각을 입력해 주세요.");
      return;
    }
    setBusy(true);
    setFormError("");
    try {
      const body = JSON.stringify({ title: form.title.trim(), starts_at, ends_at, notes: form.notes });
      if (form.id) await api(`/api/calendar/local/events/${form.id}`, { method: "PATCH", body });
      else await api("/api/calendar/local/events", { method: "POST", body });
      setNotice(form.id ? "일정을 수정했습니다." : "일정을 만들었습니다.");
      setForm(null);
      await load();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "일정을 저장하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function deleteEvent() {
    if (!form?.id) return;
    if (!window.confirm(`"${form.title || "일정"}" 일정을 삭제할까요? 삭제하면 되돌릴 수 없습니다.`)) return;
    setBusy(true);
    setFormError("");
    try {
      await api(`/api/calendar/local/events/${form.id}`, { method: "DELETE" });
      setNotice("일정을 삭제했습니다.");
      setForm(null);
      await load();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "일정을 삭제하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function proposeToGoogle() {
    if (!form) return;
    const starts_at = fromDateTimeLocal(form.start);
    const ends_at = fromDateTimeLocal(form.end);
    if (!form.title.trim() || !starts_at || !ends_at) {
      setFormError("일정 이름과 시작·종료 시각을 입력해 주세요.");
      return;
    }
    setBusy(true);
    setFormError("");
    try {
      await api("/api/calendar/proposals", {
        method: "POST",
        body: JSON.stringify({
          title: form.title.trim(),
          starts_at,
          ends_at,
          notes: form.notes,
          provider: "google-calendar",
          idempotency_key: crypto.randomUUID(),
        }),
      });
      setNotice("Google 일정 생성 요청을 보냈습니다. 아래 승인 목록에서 승인하면 반영됩니다.");
      setForm(null);
      await load();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Google 일정 제안을 만들지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  async function decideApproval(id: string, decision: "approve" | "reject") {
    setFormError("");
    try {
      await api(`/api/approvals/${id}/${decision}`, { method: "POST" });
      setNotice(decision === "approve" ? "승인했습니다. 캘린더에 반영됐습니다." : "요청을 거절했습니다.");
      await load();
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "승인 요청을 처리하지 못했습니다.");
    }
  }

  async function connectGoogle() {
    setFormError("");
    try {
      const result = await api<{ authorization_url: string }>("/api/integrations/google-calendar/connect", { method: "POST" });
      window.location.assign(result.authorization_url);
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Google 연결을 시작하지 못했습니다.");
    }
  }

  return (
    <section className="page-panel calendar-panel">
      <div className="page-heading">
        <div>
          <div className="eyebrow">MY CALENDAR</div>
          <h1>일정</h1>
          <p>내 캘린더는 Google 연결과 상관없이 항상 여기 있습니다. Google 일정은 연결하면 읽기 전용으로 겹쳐 보여요.</p>
        </div>
        <span className="page-icon calendar-icon">◷</span>
      </div>

      <div className="ce-toolbar">
        <div className="ce-view-switch" role="group" aria-label="보기 전환">
          {(["month", "week", "day"] as CalendarView[]).map((item) => (
            <button
              key={item}
              type="button"
              className={view === item ? "active" : ""}
              aria-pressed={view === item}
              onClick={() => setView(item)}
            >
              {VIEW_LABELS[item]}
            </button>
          ))}
        </div>
        <div className="ce-nav">
          <button type="button" aria-label="이전" onClick={() => step(-1)}>‹</button>
          <button type="button" onClick={() => setAnchor(todayKey() ?? anchor)}>오늘</button>
          <button type="button" aria-label="다음" onClick={() => step(1)}>›</button>
        </div>
        <h2 className="ce-title">{viewTitle(view, anchor)}</h2>
        <div className="ce-google">
          <span className={`ce-chip ${chip.tone}`}>{chip.label}</span>
          {chip.canRetry && <button type="button" className="ce-link" onClick={() => void load()}>다시 시도</button>}
          {googleStatus !== "connected" && googleConfigured && (
            <button type="button" className="ce-link" onClick={() => void connectGoogle()}>Google 연결</button>
          )}
        </div>
      </div>

      {loadError && (
        <div className="ce-banner error" role="alert">
          <span>{loadError}</span>
          <button type="button" className="ce-link" onClick={() => void load()}>다시 시도</button>
        </div>
      )}
      {loading && localEvents.length === 0 && <div className="ce-loading" role="status">일정을 불러오는 중…</div>}
      {notice && <div className="ce-banner" role="status">{notice}</div>}

      <div className={`ce-layout ${form ? "with-form" : ""}`}>
        <div className={`ce-grid ce-grid-${view}`} aria-label={`${viewTitle(view, anchor)} 격자`}>
          {view !== "day" && (
            <div className="ce-weekdays">
              {WEEKDAY_LABELS.map((label) => (
                <div key={label} className="ce-weekday">{label}</div>
              ))}
            </div>
          )}
          {view === "day" ? (
            <div className="ce-hours">
              {grid.cells.map((cell) => {
                const dayEvents = (eventsByDay.get(cell.key) || []).filter(
                  (event) => seoulTimeLabel(event.starts_at).slice(0, 2) === String(cell.hour).padStart(2, "0"),
                );
                return (
                  <div className="ce-hour-row" key={`hour-${cell.hour}`}>
                    <span className="ce-hour-label">{String(cell.hour).padStart(2, "0")}:00</span>
                    <button
                      type="button"
                      className="ce-hour-slot"
                      aria-label={`${cell.month}월 ${cell.day}일 ${cell.hour}시에 일정 만들기`}
                      onClick={() => openCreate(cell.key, cell.hour ?? 9)}
                    >
                      {dayEvents.map((event) => (
                        <EventChip key={`${event.id}-${cell.hour}`} event={event} onSelect={openEdit} />
                      ))}
                    </button>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="ce-weeks">
              {grid.weeks.map((week) => (
                <div className="ce-week" key={`week-${week[0].key}`}>
                  {week.map((cell) => {
                    const dayEvents = eventsByDay.get(cell.key) || [];
                    return (
                      <div
                        className={`ce-cell ${cell.inMonth ? "" : "out"} ${today === cell.key ? "today" : ""}`}
                        key={cell.key}
                      >
                        <button
                          type="button"
                          className="ce-cell-add"
                          aria-label={`${cell.month}월 ${cell.day}일 일정 만들기`}
                          onClick={() => openCreate(cell.key)}
                        />
                        <div className="ce-cell-head">
                          <span className="ce-cell-day">{cell.day}</span>
                        </div>
                        <div className="ce-cell-events">
                          {dayEvents.slice(0, 3).map((event) => (
                            <EventChip key={`${cell.key}-${event.source}-${event.id}`} event={event} onSelect={openEdit} />
                          ))}
                          {dayEvents.length > 3 && <span className="ce-more">+{dayEvents.length - 3}</span>}
                        </div>
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>
          )}
        </div>

        {form && (
          <form className="ce-form" onSubmit={saveEvent}>
            <div className="ce-form-head">
              <h2>{form.id ? "일정 수정" : "새 일정"}</h2>
              <button type="button" className="ce-link" onClick={() => { setForm(null); setFormError(""); }}>닫기</button>
            </div>
            <label className="ce-field">일정 이름
              <input value={form.title} maxLength={200} onChange={(changeEvent) => setForm({ ...form, title: changeEvent.target.value })} placeholder="예: 치과 정기 검진" />
            </label>
            <label className="ce-field">시작
              <input type="datetime-local" value={form.start} onChange={(changeEvent) => setForm({ ...form, start: changeEvent.target.value })} />
            </label>
            <label className="ce-field">종료
              <input type="datetime-local" value={form.end} onChange={(changeEvent) => setForm({ ...form, end: changeEvent.target.value })} />
            </label>
            <label className="ce-field">메모 (선택)
              <textarea value={form.notes} maxLength={2000} rows={2} onChange={(changeEvent) => setForm({ ...form, notes: changeEvent.target.value })} placeholder="위치, 준비물 등" />
            </label>
            {formError && <div className="ce-form-error" role="alert">{formError}</div>}
            <div className="ce-form-actions">
              <button type="submit" className="ce-primary" disabled={busy}>{busy ? "저장 중…" : form.id ? "저장" : "만들기"}</button>
              {form.id && <button type="button" className="ce-danger" disabled={busy} onClick={() => void deleteEvent()}>삭제</button>}
              {!form.id && (
                <button
                  type="button"
                  className="ce-secondary"
                  disabled={busy || googleStatus !== "connected"}
                  title={googleStatus === "connected" ? "승인 후 Google Calendar에 반영됩니다" : "Google을 연결하면 쓸 수 있습니다"}
                  onClick={() => void proposeToGoogle()}
                >
                  Google에 만들기
                </button>
              )}
            </div>
            <p className="ce-form-note">
              여기서 만드는 일정은 morrow 자체 캘린더에 바로 저장됩니다. Google에 만들려면 승인이 필요합니다.
            </p>
          </form>
        )}
      </div>

      <div className="ce-agenda">
        <div className="section-title-row">
          <div><h2>이 기간 일정</h2><span>{agenda.length}개</span></div>
          <span className="ce-legend"><i className="ce-legend-local" />내 캘린더<i className="ce-legend-google" />Google (읽기 전용)</span>
        </div>
        {agenda.length ? (
          <div className="ce-agenda-list">
            {agenda.map((event) => (
              <article className={`ce-agenda-item ${event.source === "google" ? "google" : ""}`} key={`${event.source}-${event.id}-${event.starts_at}`}>
                <div className="ce-agenda-copy">
                  <strong>{event.title}</strong>
                  <span>{eventTimeRangeLabel(event)}{event.source === "google" ? " · Google 읽기 전용" : ""}</span>
                  {event.notes && <small>{event.notes}</small>}
                </div>
                {canEditEvent(event) ? (
                  <button type="button" className="ce-link" onClick={() => openEdit(event)}>수정</button>
                ) : (
                  <span className="ce-readonly-tag">읽기 전용</span>
                )}
              </article>
            ))}
          </div>
        ) : (
          <div className="empty-state compact">
            <div className="empty-state-icon">◷</div>
            <strong>이 기간에는 일정이 없습니다</strong>
            <span>격자의 빈 칸을 눌러 바로 만들 수 있어요.</span>
          </div>
        )}
      </div>

      {approvals.length > 0 && (
        <section className="ce-approvals" aria-labelledby="ce-approvals-title">
          <div className="section-title-row">
            <div><h2 id="ce-approvals-title">승인 및 요청 상태</h2><span>Google 일정 생성은 승인한 뒤에만 반영됩니다.</span></div>
          </div>
          {approvals.map((item) => (
            <article className="ce-approval" key={item.id}>
              <div className="ce-approval-copy">
                <strong>{String(item.payload?.title || "일정")}</strong>
                <span>{APPROVAL_LABELS[item.status] || item.status}</span>
              </div>
              {item.status === "pending" && (
                <div className="ce-approval-actions">
                  <button type="button" className="ce-primary" onClick={() => void decideApproval(item.id, "approve")}>승인</button>
                  <button type="button" className="ce-secondary" onClick={() => void decideApproval(item.id, "reject")}>거절</button>
                </div>
              )}
            </article>
          ))}
        </section>
      )}

      <div className="info-banner">
        <span className="info-mark">i</span>
        <p>
          <strong>내 캘린더</strong>는 이 서버의 내 계정에만 저장되고 Google과 동기화되지 않습니다.
          {googleStatus === "disconnected" && googleConfigured ? " Google을 연결하면 Google 일정도 함께 볼 수 있습니다." : ""}
          {googleStatus === "disconnected" && !googleConfigured ? " 서버에 Google OAuth 설정이 없어 Google 일정은 표시되지 않습니다." : ""}
          {googleStatus === "error" ? " Google 일정을 불러오지 못했지만 내 캘린더는 그대로 사용할 수 있습니다." : ""}
        </p>
      </div>
    </section>
  );
}
