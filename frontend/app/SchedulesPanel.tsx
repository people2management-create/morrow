"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { Bell, CalendarClock, Check, Play, Plus, RefreshCw, Trash2 } from "lucide-react";
import { api, formatDate, Schedule, ScheduleNotification } from "@/lib/api";

const runStatusLabel: Record<string, string> = {
  running: "진행 중",
  completed: "완료",
  failed: "실패",
  skipped: "건너뜀",
};

export default function SchedulesPanel() {
  const [schedules, setSchedules] = useState<Schedule[]>([]);
  const [notifications, setNotifications] = useState<ScheduleNotification[]>([]);
  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  const [kind, setKind] = useState<"cron" | "once">("cron");
  const [cron, setCron] = useState("0 8 * * *");
  const [runAt, setRunAt] = useState("");
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const runRequestIds = useRef(new Map<string, string>());

  const refresh = useCallback(async () => {
    try {
      const [scheduleItems, notificationItems] = await Promise.all([
        api<Schedule[]>("/api/schedules"),
        api<ScheduleNotification[]>("/api/notifications"),
      ]);
      setSchedules(scheduleItems);
      setNotifications(notificationItems);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "예약·알림을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  useEffect(() => {
    const refreshWhenVisible = () => {
      if (document.visibilityState === "visible") void refresh();
    };
    const timer = window.setInterval(refreshWhenVisible, 30_000);
    window.addEventListener("focus", refreshWhenVisible);
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", refreshWhenVisible);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [refresh]);

  async function createSchedule(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || !prompt.trim() || submitting) return;
    setSubmitting(true);
    setError("");
    setNotice("");
    try {
      const payload = kind === "cron"
        ? { name: name.trim(), prompt: prompt.trim(), cron_expr: cron.trim(), run_at: null, timezone: "Asia/Seoul" }
        : { name: name.trim(), prompt: prompt.trim(), cron_expr: null, run_at: new Date(runAt).toISOString(), timezone: "Asia/Seoul" };
      await api<Schedule>("/api/schedules", { method: "POST", body: JSON.stringify(payload) });
      setName("");
      setPrompt("");
      setNotice("예약 작업을 저장했습니다. 서버 실행은 SCHEDULER_ENABLED=1과 AGENT_MODE=auto가 모두 필요합니다.");
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "예약 작업을 저장하지 못했습니다.");
    } finally {
      setSubmitting(false);
    }
  }

  async function toggleSchedule(item: Schedule) {
    setBusyId(item.id);
    setError("");
    try {
      await api<Schedule>(`/api/schedules/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: !item.enabled }),
      });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "예약 설정을 바꾸지 못했습니다.");
    } finally {
      setBusyId(null);
    }
  }

  async function runNow(item: Schedule) {
    setBusyId(item.id);
    setError("");
    setNotice("");
    try {
      const requestId = runRequestIds.current.get(item.id) || crypto.randomUUID();
      runRequestIds.current.set(item.id, requestId);
      const result = await api<{ status: string; error?: string | null }>(`/api/schedules/${item.id}/run-now`, {
        method: "POST",
        body: JSON.stringify({ request_id: requestId }),
      });
      runRequestIds.current.delete(item.id);
      if (result.status === "skipped") {
        setNotice(result.error || "AGENT_MODE가 auto가 아니거나 일일 한도에 도달해 실행을 건너뛰었습니다.");
      } else if (result.status === "failed") {
        setError(result.error || "예약 작업 실행에 실패했습니다.");
      } else {
        setNotice("예약 작업을 실행했습니다. 결과와 승인 대기 항목은 알림에서 확인할 수 있습니다.");
      }
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "지금 실행하지 못했습니다.");
    } finally {
      setBusyId(null);
    }
  }

  async function removeSchedule(item: Schedule) {
    if (!window.confirm(`“${item.name}” 예약과 연결된 실행·알림 기록을 삭제할까요?`)) return;
    setBusyId(item.id);
    setError("");
    try {
      await api(`/api/schedules/${item.id}`, { method: "DELETE" });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "예약을 삭제하지 못했습니다.");
    } finally {
      setBusyId(null);
    }
  }

  async function markRead(item: ScheduleNotification) {
    setBusyId(item.id);
    setError("");
    try {
      const changed = await api<ScheduleNotification>(`/api/notifications/${item.id}/read`, { method: "POST" });
      setNotifications(current => current.map(row => row.id === changed.id ? changed : row));
    } catch (err) {
      setError(err instanceof Error ? err.message : "알림을 읽음 처리하지 못했습니다.");
    } finally {
      setBusyId(null);
    }
  }

  return <section className="page-panel">
    <div className="page-heading">
      <div><div className="eyebrow">SCHEDULES & NOTIFICATIONS</div><h1>예약·알림</h1><p>반복 또는 한 번 실행할 작업을 관리하고, 실행 결과와 승인 대기 알림을 확인합니다.</p></div>
      <span className="page-icon calendar-icon"><CalendarClock className="icon" aria-hidden="true" /></span>
    </div>

    <div className="info-banner"><span className="info-mark">i</span><p><strong>실행 안전장치</strong> 예약 실행은 서버의 <code>SCHEDULER_ENABLED=1</code>과 <code>AGENT_MODE=auto</code>가 모두 필요합니다. 쓰기·외부 변경·실행 도구는 자동 처리되지 않고 기존 승인 절차에서 대기합니다. 반복 시간은 한국 시간 기준이며 최소 간격은 15분입니다.</p></div>
    {error && <div className="inline-error" role="alert">{error}</div>}
    {notice && <div className="info-banner" role="status"><Check className="icon" aria-hidden="true" /><p>{notice}</p></div>}

    <div className="section-title-row"><div><h2>새 예약</h2><span>작업 요청은 본인 계정에 저장됩니다.</span></div></div>
    <form className="code-request-form" onSubmit={createSchedule}>
      <div className="form-grid">
        <label className="field-label">예약 이름<input required maxLength={100} value={name} onChange={event => setName(event.target.value)} placeholder="예: 아침 일정 브리핑" style={{ height: 39, border: "1px solid #e4e5ea", borderRadius: 8, padding: "0 12px" }} /></label>
        <label className="field-label">실행 방식<select value={kind} onChange={event => setKind(event.target.value as "cron" | "once")}><option value="cron">반복 실행</option><option value="once">한 번 실행</option></select></label>
        {kind === "cron"
          ? <label className="field-label">Cron 표현식 · Asia/Seoul<input required maxLength={100} value={cron} onChange={event => setCron(event.target.value)} placeholder="0 8 * * *" style={{ height: 39, border: "1px solid #e4e5ea", borderRadius: 8, padding: "0 12px" }} /><small>예: 0 8 * * * 는 매일 오전 8시입니다. 최소 반복 간격은 15분입니다.</small></label>
          : <label className="field-label">실행 시각 · 기기 현지 시간<input required type="datetime-local" value={runAt} onChange={event => setRunAt(event.target.value)} style={{ height: 39, border: "1px solid #e4e5ea", borderRadius: 8, padding: "0 12px" }} /><small>서버는 시간대를 포함한 시각으로 저장하며 현재보다 최소 15분 뒤여야 합니다.</small></label>}
      </div>
      <label className="field-label">실행할 요청<textarea required maxLength={4000} rows={4} value={prompt} onChange={event => setPrompt(event.target.value)} placeholder="예: 오늘 일정과 읽지 않은 문서를 요약해줘" /></label>
      <div className="form-footer"><span>사용자당 예약 최대 10개 · 하루 실행 최대 20회</span><button className="primary-btn" disabled={submitting || !name.trim() || !prompt.trim() || (kind === "cron" ? !cron.trim() : !runAt)}><Plus className="icon" aria-hidden="true" />{submitting ? "저장 중…" : "예약 저장"}</button></div>
    </form>

    <div className="section-title-row"><div><h2>예약 목록</h2><span>{schedules.length}개</span></div><button type="button" className="secondary-btn" onClick={() => void refresh()} disabled={loading}><RefreshCw className="icon" aria-hidden="true" />새로고침</button></div>
    {loading ? <div className="empty-state compact" role="status">불러오는 중…</div> : schedules.length ? <div className="event-list">
      {schedules.map(item => <article className="event-item" key={item.id} style={{ alignItems: "flex-start" }}>
        <div className="event-copy" style={{ minWidth: 0 }}>
          <strong>{item.name} <span style={{ color: item.enabled ? "#498b70" : "#a0a2ab", fontWeight: 500 }}>{item.enabled ? "· 켜짐" : "· 꺼짐"}</span></strong>
          <span>{item.cron_expr ? `Cron ${item.cron_expr} · ${item.timezone}` : item.run_at ? `한 번 실행 · ${formatDate(item.run_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : "실행 시각 미설정"}</span>
          <small style={{ overflowWrap: "anywhere" }}>{item.prompt}</small>
          <small>{item.next_run_at ? `다음 실행: ${formatDate(item.next_run_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : "다음 실행 없음"}</small>
          {item.runs?.length ? <details style={{ marginTop: 5 }}><summary style={{ cursor: "pointer", color: "#777b87", fontSize: 10 }}>최근 실행 {item.runs.length}건</summary>{item.runs.map(run => <small key={run.id} style={{ display: "block", marginTop: 4 }}>{runStatusLabel[run.status] || run.status} · {formatDate(run.scheduled_for, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}{run.error ? ` · ${run.error}` : ""}</small>)}</details> : null}
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "flex-end", gap: 6, marginLeft: "auto" }}>
          <button type="button" className="secondary-btn" disabled={busyId !== null} onClick={() => void toggleSchedule(item)}>{item.enabled ? "끄기" : "켜기"}</button>
          <button type="button" className="secondary-btn" disabled={busyId !== null} onClick={() => void runNow(item)}><Play className="icon" aria-hidden="true" />지금 실행</button>
          <button type="button" className="danger-btn" disabled={busyId !== null} onClick={() => void removeSchedule(item)} aria-label={`${item.name} 예약 삭제`}><Trash2 className="icon" aria-hidden="true" />삭제</button>
        </div>
      </article>)}
    </div> : <div className="empty-state compact"><div className="empty-state-icon"><CalendarClock className="icon" aria-hidden="true" /></div><strong>저장된 예약이 없습니다</strong><span>새 예약을 만들면 여기에 표시됩니다.</span></div>}

    <div className="section-title-row"><div><h2><Bell className="icon" aria-hidden="true" /> 알림</h2><span>{notifications.filter(item => !item.read_at).length}개 읽지 않음</span></div></div>
    {notifications.length ? <div className="event-list">
      {notifications.map(item => <article className="event-item" key={item.id} style={{ alignItems: "flex-start", background: item.read_at ? "#fff" : "#fbfaff" }}>
        <div className="event-copy" style={{ minWidth: 0 }}><strong>{item.title}</strong><span>{formatDate(item.created_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}{item.read_at ? " · 읽음" : " · 새 알림"}</span><small style={{ overflowWrap: "anywhere" }}>{item.body}</small></div>
        {!item.read_at && <button type="button" className="secondary-btn" disabled={busyId !== null} onClick={() => void markRead(item)}><Check className="icon" aria-hidden="true" />읽음 처리</button>}
      </article>)}
    </div> : <div className="empty-state compact"><div className="empty-state-icon"><Bell className="icon" aria-hidden="true" /></div><strong>새 알림이 없습니다</strong><span>예약 실행 결과와 승인 대기 상태가 여기에 표시됩니다.</span></div>}
  </section>;
}
