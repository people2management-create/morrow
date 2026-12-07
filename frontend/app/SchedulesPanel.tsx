"use client";

import { useEffect, useState } from "react";
import { api, formatDate } from "@/lib/api";

type Schedule = { id: string; name: string; prompt: string; cron_expr?: string | null; run_at?: string | null; timezone: string; enabled: boolean; next_run_at?: string | null };
type Notification = { id: string; title: string; body: string; read: boolean; created_at: string };

export default function SchedulesPanel() {
  const [schedules, setSchedules] = useState<Schedule[]>([]);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  const [cron, setCron] = useState("0 8 * * *");
  const [message, setMessage] = useState("");
  const refresh = async () => {
    const [items, notices] = await Promise.all([api<Schedule[]>("/api/schedules"), api<Notification[]>("/api/notifications")]);
    setSchedules(items); setNotifications(notices);
  };
  useEffect(() => { void refresh().catch(() => setMessage("예약 작업을 불러오지 못했습니다.")); }, []);
  async function create() {
    if (!name.trim() || !prompt.trim()) return setMessage("이름과 실행할 요청을 입력해 주세요.");
    try { await api("/api/schedules", { method: "POST", body: JSON.stringify({ name, prompt, cron_expr: cron, timezone: "Asia/Seoul", enabled: true }) }); setName(""); setPrompt(""); setMessage("예약 작업을 만들었습니다."); await refresh(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "예약 작업을 만들지 못했습니다."); }
  }
  async function runNow(id: string) { try { await api(`/api/schedules/${id}/run-now`, { method: "POST" }); setMessage("실행을 요청했습니다. 결과는 알림으로 표시됩니다."); await refresh(); } catch (error) { setMessage(error instanceof Error ? error.message : "실행하지 못했습니다."); } }
  async function remove(id: string) { try { await api(`/api/schedules/${id}`, { method: "DELETE" }); await refresh(); } catch (error) { setMessage(error instanceof Error ? error.message : "삭제하지 못했습니다."); } }
  async function read(id: string) { await api(`/api/notifications/${id}/read`, { method: "POST" }); await refresh(); }
  return <section className="settings-section" aria-label="예약 작업과 알림">
    <div className="section-title-row"><div><h2>예약·알림</h2><span>기본값은 꺼져 있으며, 생성과 외부 변경은 승인 후 진행됩니다.</span></div></div>
    <div className="settings-card">
      <label>이름<input value={name} onChange={event => setName(event.target.value)} placeholder="아침 브리핑" /></label>
      <label>실행할 요청<textarea value={prompt} onChange={event => setPrompt(event.target.value)} placeholder="오늘 일정과 중요한 알림을 요약해 주세요." rows={3} /></label>
      <label>cron (서울 시간)<input value={cron} onChange={event => setCron(event.target.value)} /></label>
      <button className="primary-btn" type="button" onClick={() => void create()}>예약 작업 추가</button>
      {message && <p role="status">{message}</p>}
    </div>
    <div className="settings-card">{schedules.length ? schedules.map(item => <div key={item.id} className="settings-card-copy"><strong>{item.name}</strong><span>{item.cron_expr || item.run_at} · 다음 실행 {item.next_run_at ? formatDate(item.next_run_at) : "없음"}</span><p>{item.prompt}</p><button className="secondary-btn" type="button" onClick={() => void runNow(item.id)}>지금 실행</button> <button className="secondary-btn" type="button" onClick={() => void remove(item.id)}>삭제</button></div>) : <p>등록된 예약 작업이 없습니다.</p>}</div>
    <div className="settings-card"><h3>알림</h3>{notifications.length ? notifications.map(item => <button key={item.id} type="button" onClick={() => !item.read && void read(item.id)}><strong>{item.title}</strong><span>{item.read ? "읽음" : "새 알림"} · {formatDate(item.created_at)}</span><p>{item.body}</p></button>) : <p>새 알림이 없습니다.</p>}</div>
  </section>;
}
