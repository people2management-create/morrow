"use client";

import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, ArrowUp, Brain, CalendarDays, Check, Code2, Image, LockKeyhole, MessageSquareText, Paperclip, Plus, Search, Settings2, Sparkles, X, type LucideIcon } from "lucide-react";
import AgentWorkspace from "./AgentWorkspace";
import PwaRegister from "./PwaRegister";
import SandboxApprovalPreview from "./SandboxApprovalPreview";
import ContextCompaction from "./ContextCompaction";
import McpSettings from "./McpSettings";
import PushSettings from "./PushSettings";
import SchedulesPanel from "./SchedulesPanel";
import TasksPanel from "./TasksPanel";
import TopicsPanel from "./TopicsPanel";
import MetricsPanel from "./MetricsPanel";
import { FEATURE_TABS, clearFeatureTabAvailabilityCache, useFeatureTabAvailability } from "./featureTabs";
import {
  api, fetchImage, streamApi, Approval, AuditItem, CalendarEvent, ClearEvent, Conversation, ConversationSearchResult, DocumentItem, formatBytes,
  formatDate, GeneratedImage, ImageModelInfo, ImageModelList, imageModelLabel, IMAGE_MODEL_STORAGE_KEY, Integration, Memory, Message, OrchestratorAgentId, OrchestratorRun, User,
} from "@/lib/api";
import { clearLegacySessionToken } from "@/lib/legacy-session";
import MarkdownMessage from "@/lib/MarkdownMessage.mjs";

type View = "chat" | "orchestrator" | "memory" | "calendar" | "code" | "images" | "schedules" | "settings" | "tasks" | "topics" | "metrics";

function Icon({ name }: { name: string }) {
  const icons: Record<string, LucideIcon> = {
    chat: MessageSquareText, plus: Plus, search: Search, memory: Brain,
    calendar: CalendarDays, settings: Settings2, send: ArrowUp, clip: Paperclip,
    close: X, check: Check, arrow: ArrowRight, lock: LockKeyhole,
    code: Code2, image: Image, agents: Sparkles,
  };
  const IconComponent = icons[name] || MessageSquareText;
  return <IconComponent className="icon" aria-hidden="true" strokeWidth={1.7} />;
}

function BrandMark() {
  return <div className="brand-mark" aria-hidden="true"><span /><span /><span /><span /></div>;
}

function AuthScreen({ onAuthenticated }: { onAuthenticated: (user: User) => void }) {
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [signupMode, setSignupMode] = useState<"open" | "invite" | "closed" | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const canSignup = signupMode === "open" || signupMode === "invite";
  useEffect(() => {
    let active = true;
    api<{ signup_mode: "open" | "invite" | "closed" }>("/api/auth/config")
      .then(({ signup_mode }) => {
        if (active && ["open", "invite", "closed"].includes(signup_mode)) setSignupMode(signup_mode);
      })
      .catch(() => { if (active) setSignupMode(null); });
    return () => { active = false; };
  }, []);
  async function submit(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError("");
    try {
      const body = { email, password, ...(mode === "signup" && signupMode === "invite" ? { invite_code: inviteCode } : {}) };
      const result = await api<{ token?: string; user: User }>(`/api/auth/${mode}`, { method: "POST", body: JSON.stringify(body) });
      onAuthenticated(result.user);
    } catch (err) { setError(err instanceof Error ? err.message : "로그인할 수 없습니다."); }
    finally { setBusy(false); }
  }
  return <main className="auth-shell">
    <div className="auth-art">
      <div className="auth-brand"><BrandMark /><span>morrow</span></div>
      <div className="art-copy"><div className="eyebrow">YOUR PERSONAL WORKSPACE</div><h1>생각을 정리하고,<br />일을 앞으로.</h1><p>검색부터 문서, 기억, 일정까지.<br />당신의 방식에 맞는 차분한 AI 비서.</p></div>
      <div className="art-orb orb-a" /><div className="art-orb orb-b" />
      <div className="art-footer">당신이 승인한 일만 실행합니다.</div>
    </div>
    <div className="auth-panel"><div className="mobile-brand"><BrandMark /><span>morrow</span></div>
      <form className="auth-form" onSubmit={submit}>
        <div className="eyebrow">PERSONAL AGENT · MVP</div><h2>{mode === "signup" ? "작업 공간 만들기" : "다시 오셨네요"}</h2><p className="muted">{mode === "signup" ? "이메일과 비밀번호로 로컬 데모 계정을 시작하세요." : "계정에 로그인해 작업을 이어가세요."}</p>
        <label className="field-label" htmlFor="email">이메일</label><input id="email" type="email" autoComplete="email" required value={email} onChange={e => setEmail(e.target.value)} placeholder="you@example.com" />
        <label className="field-label" htmlFor="password">비밀번호</label><input id="password" type="password" autoComplete={mode === "signup" ? "new-password" : "current-password"} minLength={8} required value={password} onChange={e => setPassword(e.target.value)} placeholder="8자 이상" />
        {mode === "signup" && signupMode === "invite" && <><label className="field-label" htmlFor="invite-code">초대 코드</label><input id="invite-code" type="text" autoComplete="off" required value={inviteCode} onChange={e => setInviteCode(e.target.value)} /></>}
        {error && <div className="inline-error" role="alert">{error}</div>}
        <button className="primary-btn full-btn" disabled={busy}>{busy ? "확인 중…" : mode === "signup" ? "계정 만들기" : "로그인"}<Icon name="arrow" /></button>
        {canSignup && <div className="auth-switch">{mode === "signup" ? "이미 계정이 있나요?" : "처음이신가요?"} <button type="button" onClick={() => { setMode(mode === "signup" ? "login" : "signup"); setError(""); }}>{mode === "signup" ? "로그인" : "계정 만들기"}</button></div>}
        {signupMode === "closed" && <p className="muted" role="status">가입은 현재 닫혀 있습니다.</p>}
        <a className="auth-preview-link" href="/demo">계정 없이 앱 미리보기 <span>→</span></a>
        <div className="privacy-note"><Icon name="lock" /><span>개발용 MVP입니다. 계정과 데이터는 이 서버의 로컬 SQLite에 저장됩니다.</span></div>
      </form>
    </div>
  </main>;
}

function ImageProgress({ model, elapsed }: { model?: ImageModelInfo; elapsed: number }) {
  const eta = model?.eta_seconds ?? 30;
  const percent = Math.min(95, Math.round((elapsed / (eta + 10)) * 100));
  const over = elapsed > eta + 10;
  return <div className="image-progress" role="status" aria-live="polite">
    <div className="image-progress-bar"><span style={{ width: `${over ? 95 : percent}%` }} className={over ? "indeterminate" : ""} /></div>
    <p><strong>{model?.name ?? "그림"} 생성 중… {elapsed}초 경과</strong>{" "}
      {over ? "예상보다 조금 더 걸리고 있어요. 이 화면을 닫지 말고 기다려 주세요." : `보통 약 ${eta}초 걸립니다. 모델을 바꿨다면 불러오는 데 10~20초가 더 걸릴 수 있어요.`}</p>
  </div>;
}

function toolLabel(name: string) {
  return ({ "memory.propose": "기억 저장", "calendar.create": "일정 생성", "image.generate": "이미지 생성", "web.search": "웹 검색", "document.read": "문서 읽기", web_search: "웹 검색", read_document: "문서 읽기", search_documents: "문서 검색", list_memories: "기억 조회", save_memory_proposal: "기억 저장 제안", calendar_list_events: "일정 조회", calendar_propose_event: "일정 생성 제안", generate_image: "이미지 생성", current_time: "현재 시각 확인", search_conversations: "대화 검색" } as Record<string, string>)[name] || name;
}

function ToolActivity({ events }: { events?: Message["tool_events"] }) {
  if (!events?.length) return null;
  return <details className="tool-activity">
    <summary><span className="tool-activity-title">도구 사용</span><span className="tool-activity-count">{events.length}개</span></summary>
    <div className="tool-event-list">{events.map(event => <div className="tool-event" key={event.id}>
      <div className="tool-event-heading"><strong>{toolLabel(event.name)}</strong>{event.suspected_injection && <span className="tool-event-warning" role="status">외부 내용에 지시문 의심</span>}<span className={`tool-event-status ${event.status === "approval_pending" ? "pending" : event.ok === false ? "error" : ""}`}>{event.status === "approval_pending" ? "승인 대기" : event.ok === false ? "확인 필요" : event.status === "running" ? "진행 중" : "완료"}</span></div>
      {event.args_summary && <small>{event.args_summary}</small>}{event.summary && <p>{event.summary}</p>}
      {event.approval && <div className="tool-approval-safe"><span>승인 ID</span><code>{event.approval.approval_id}</code>{event.approval.kind && <span>종류: {event.approval.kind}</span>}</div>}
    </div>)}</div>
  </details>;
}

function UsedMemories({ memoryIds, memories }: { memoryIds?: string[]; memories: Memory[] }) {
  if (!memoryIds?.length) return null;
  return <details className="memory-use-details">
    <summary>사용한 기억 보기 ({memoryIds.length})</summary>
    <ul>{memoryIds.map(id => {
      const memory = memories.find(item => item.id === id);
      return <li key={id}>{memory?.content || "현재 활성 기억 목록에서 찾을 수 없습니다."}</li>;
    })}</ul>
  </details>;
}

function ApprovalCard({ item, onDecision }: { item: Approval; onDecision: (id: string, decision: "approve" | "reject") => void }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (item.status !== "pending" || !item.expires_at) return;
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [item.status, item.expires_at]);
  const payload = item.payload || {};
  const kindLabel = item.kind === "memory.propose" ? "기억 저장" : item.kind === "image.generate" ? "이미지 생성" : item.kind === "calendar.create" ? "일정 생성" : item.kind;
  const expiredByClock = item.status === "pending" && Boolean(item.expires_at && Date.parse(item.expires_at) <= now);
  const displayStatus = expiredByClock ? "expired" : item.status;
  const statusLabel = displayStatus === "pending" ? "승인 대기" : displayStatus === "processing" ? "처리 중" : displayStatus === "failed" ? "실패" : displayStatus === "approved" ? "승인 완료" : displayStatus === "expired" ? "만료됨" : "거절됨";
  const statusClass = displayStatus === "pending" ? "pending-pill" : `approval-state-pill ${displayStatus}`;
  const minutesLeft = item.expires_at ? Math.max(0, Math.ceil((Date.parse(item.expires_at) - now) / 60_000)) : null;
  const remainingLabel = minutesLeft === null ? "만료 없음" : minutesLeft >= 60 ? `${Math.floor(minutesLeft / 60)}시간 ${minutesLeft % 60}분` : `${minutesLeft}분`;
  return <article className="approval-card">
    <div className="approval-header"><span className={statusClass}>{displayStatus === "pending" && <i />}{statusLabel}</span><span className="approval-kind">{kindLabel}</span></div>
    <h3>{item.kind === "memory.propose" ? "새 기억 저장 제안" : item.kind === "image.generate" ? "새 이미지 생성 제안" : payload.title || "승인 요청"}</h3>
    <div className="approval-details">
      {item.kind === "calendar.create" && payload.starts_at && <div><span>시작</span><strong>{formatDate(payload.starts_at, { year: "numeric", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit" })}</strong></div>}
      {item.kind === "calendar.create" && payload.ends_at && <div><span>종료</span><strong>{formatDate(payload.ends_at, { hour: "2-digit", minute: "2-digit" })}</strong></div>}
      {item.kind === "calendar.create" && payload.notes && <div><span>메모</span><strong>{payload.notes}</strong></div>}
      {item.kind === "memory.propose" && payload.content && <div className="approval-detail-wide"><span>저장할 기억</span><strong>{payload.content}</strong></div>}
      {item.kind === "image.generate" && payload.prompt && <div className="approval-detail-wide"><span>프롬프트</span><strong>{payload.prompt}</strong></div>}
      {item.kind === "image.generate" && payload.model && <div><span>모델</span><strong>{payload.model}</strong></div>}
      {item.kind === "image.generate" && payload.size && <div><span>크기</span><strong>{payload.size}</strong></div>}
    </div>
    <div className="approval-boundary"><span className="info-mark">i</span><span>승인 ID: <code>{item.id}</code>{payload.destination && <> · 전달처: {payload.destination}</>} {payload.reversible !== undefined && <>· 되돌릴 수 있음: {payload.reversible ? "예" : "아니오"}</>}</span></div>
    {item.influenced_by_untrusted && <div className="approval-boundary"><span className="info-mark">!</span><span><strong>외부 콘텐츠의 영향 가능성</strong> · 외부에서 가져온 내용이 이 요청에 영향을 줬을 수 있습니다. 승인 전에 내용을 한 번 더 확인해 주세요.</span></div>}
    {displayStatus === "pending" && <p className="approval-state-note">남은 시간: {remainingLabel}{item.expires_at && <> · 만료 시각 {formatDate(item.expires_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</>}</p>}
    {displayStatus === "expired" && <p className="approval-state-note">승인 요청이 만료됐습니다. 새 요청을 만들어 주세요.</p>}
    {item.status === "processing" && <p className="approval-state-note">처리 중입니다. 중복 실행을 막기 위해 이 요청을 다시 제출하지 않습니다.</p>}
    {item.status === "failed" && <p className="approval-state-note failed">{item.result?.message || "요청을 처리하지 못했습니다."} 이 승인 요청은 자동 재시도되지 않았습니다. 필요하면 새 요청을 만드세요.</p>}
    {item.status === "pending" && !expiredByClock && <div className="approval-actions"><button className="secondary-btn" onClick={() => onDecision(item.id, "reject")}>거절</button><button className="approve-btn" onClick={() => onDecision(item.id, "approve")}><Icon name="check" /> 승인</button></div>}
  </article>;
}

export default function Home() {
  const [user, setUser] = useState<User | null>(null);
  const featureTabAvailability = useFeatureTabAvailability(user?.id ?? null);
  const [ready, setReady] = useState(false);
  const [view, setView] = useState<View>("chat");
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversationSearchResults, setConversationSearchResults] = useState<ConversationSearchResult[] | null>(null);
  const [conversationSearchLoading, setConversationSearchLoading] = useState(false);
  const [conversationSearchError, setConversationSearchError] = useState("");
  const [activeId, setActiveId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [query, setQuery] = useState("");
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const [documents, setDocuments] = useState<DocumentItem[]>([]);
  const [selectedDocs, setSelectedDocs] = useState<string[]>([]);
  const [memories, setMemories] = useState<Memory[]>([]);
  const [proposedMemories, setProposedMemories] = useState<Memory[]>([]);
  const [memoryDraft, setMemoryDraft] = useState("");
  const [editingMemory, setEditingMemory] = useState<string | null>(null);
  const [memoryDecisionBusy, setMemoryDecisionBusy] = useState<string | null>(null);
  const [integration, setIntegration] = useState<Integration | null>(null);
  const [events, setEvents] = useState<CalendarEvent[]>([]);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [eventTitle, setEventTitle] = useState("");
  const [eventStart, setEventStart] = useState("");
  const [eventEnd, setEventEnd] = useState("");
  const [eventNotes, setEventNotes] = useState("");
  const [audit, setAudit] = useState<AuditItem[]>([]);
  const [health, setHealth] = useState<{ status: string; model_configured: boolean; google_calendar_configured?: boolean; image_generation_configured?: boolean; provider_name?: string; is_mock?: boolean } | null>(null);
  const [codePrompt, setCodePrompt] = useState("");
  const [codeLanguage, setCodeLanguage] = useState("python");
  const [codeAnswer, setCodeAnswer] = useState("");
  const [codeDraft, setCodeDraft] = useState("");
  const [codeBusy, setCodeBusy] = useState(false);
  const [imagePrompt, setImagePrompt] = useState("");
  const [images, setImages] = useState<GeneratedImage[]>([]);
  const [imagePreviews, setImagePreviews] = useState<Record<string, string>>({});
  const [imageBusy, setImageBusy] = useState(false);
  const [imageDeleteBusy, setImageDeleteBusy] = useState<string | null>(null);
  const [imageModels, setImageModels] = useState<ImageModelInfo[]>([]);
  const [imageModel, setImageModel] = useState("");
  const [imageElapsed, setImageElapsed] = useState(0);
  const [orchestratorPrompt, setOrchestratorPrompt] = useState("");
  const [orchestratorTargets, setOrchestratorTargets] = useState<OrchestratorAgentId[]>(["calendar", "code", "image"]);
  const [orchestrationResult, setOrchestrationResult] = useState<OrchestratorRun | null>(null);
  const [orchestratorBusy, setOrchestratorBusy] = useState(false);
  const [mobileMenu, setMobileMenu] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    clearLegacySessionToken();
    api<User>("/api/me").then(setUser).catch(() => setUser(null)).finally(() => setReady(true));
    api<typeof health>("/api/health").then(setHealth).catch(() => setHealth(null));
  }, []);

  const refreshConversations = useCallback(async () => {
    if (!user) return;
    try { setConversations(await api<Conversation[]>("/api/conversations")); }
    catch (err) { setError(err instanceof Error ? err.message : "대화를 불러오지 못했습니다."); }
  }, [user]);

  useEffect(() => {
    const searchQuery = query.trim();
    if (!user || searchQuery.length < 2) {
      setConversationSearchResults(null);
      setConversationSearchLoading(false);
      setConversationSearchError("");
      return;
    }
    let active = true;
    setConversationSearchResults([]);
    setConversationSearchLoading(true);
    setConversationSearchError("");
    const timer = window.setTimeout(() => {
      api<ConversationSearchResult[]>(`/api/search/conversations?q=${encodeURIComponent(searchQuery)}`)
        .then(results => { if (active) setConversationSearchResults(results); })
        .catch(() => { if (active) setConversationSearchError("대화를 검색하지 못했습니다."); })
        .finally(() => { if (active) setConversationSearchLoading(false); });
    }, 250);
    return () => { active = false; window.clearTimeout(timer); };
  }, [query, user]);

  const refreshCalendar = useCallback(async () => {
    if (!user) return;
    try {
      const [integrations, approvalItems] = await Promise.all([
        api<Integration[]>("/api/integrations"), api<Approval[]>("/api/approvals"),
      ]);
      const google = integrations.find(item => item.provider === "google-calendar") || null;
      setIntegration(google); setApprovals(approvalItems);
      if (google?.connected) setEvents(await api<CalendarEvent[]>("/api/calendar/google-events"));
      else setEvents([]);
    } catch (err) { setError(err instanceof Error ? err.message : "캘린더 정보를 불러오지 못했습니다."); }
  }, [user]);

  const refreshOther = useCallback(async () => {
    if (!user) return;
    try {
      const [docs, memo, proposed, auditItems, status] = await Promise.all([
        api<DocumentItem[]>("/api/documents"), api<Memory[]>("/api/memories"), api<Memory[]>("/api/memories?status=proposed"), api<AuditItem[]>("/api/audit?limit=30"), api<typeof health>("/api/health"),
      ]);
      setDocuments(docs); setMemories(memo); setProposedMemories(proposed); setAudit(auditItems); setHealth(status);
    } catch (err) { setError(err instanceof Error ? err.message : "데이터를 불러오지 못했습니다."); }
  }, [user]);

  useEffect(() => {
    if (!user) return;
    refreshConversations(); refreshCalendar(); refreshOther();
  }, [user, refreshConversations, refreshCalendar, refreshOther]);

  useEffect(() => {
    if (user && view === "memory") void refreshOther();
  }, [user, view, refreshOther]);

  useEffect(() => {
    if (!user) return;
    const result = new URLSearchParams(window.location.search).get("google_calendar");
    if (result) {
      setError(result === "connected" ? "Google Calendar가 연결됐습니다." : result === "setup_required" ? "Google OAuth 설정을 확인해 주세요." : "Google Calendar 연결이 완료되지 않았습니다.");
      window.history.replaceState({}, "", window.location.pathname);
      void refreshCalendar();
    }
  }, [user, refreshCalendar]);

  useEffect(() => {
    if (!user) return;
    let active = true;
    api<ImageModelList>("/api/images/models").then(list => {
      if (!active) return;
      setImageModels(list.models);
      let saved = "";
      try { saved = window.localStorage.getItem(IMAGE_MODEL_STORAGE_KEY) || ""; } catch {}
      setImageModel(list.models.some(model => model.id === saved) ? saved : list.default);
    }).catch(() => undefined);
    return () => { active = false; };
  }, [user]);

  useEffect(() => {
    if (!imageBusy) { setImageElapsed(0); return; }
    const started = Date.now();
    const timer = window.setInterval(() => setImageElapsed(Math.floor((Date.now() - started) / 1000)), 500);
    return () => window.clearInterval(timer);
  }, [imageBusy]);

  useEffect(() => {
    if (!user) return;
    let active = true;
    api<GeneratedImage[]>("/api/images").then(async items => {
      if (!active) return;
      setImages(items);
      const previews: Record<string, string> = {};
      await Promise.all(items.map(async item => {
        try {
          const response = await fetchImage(item.url);
          if (response.ok && active) previews[item.id] = URL.createObjectURL(await response.blob());
        } catch {}
      }));
      if (active) setImagePreviews(previews);
    }).catch(() => undefined);
    return () => { active = false; };
  }, [user]);

  useEffect(() => {
    if (!user || !activeId) { setMessages([]); return; }
    api<Message[]>(`/api/conversations/${activeId}/messages`).then(setMessages).catch(err => setError(err.message));
    setSelectedDocs([]);
  }, [activeId, user]);

  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [messages, sending]);

  const activeConversation = useMemo(() => {
    const listed = conversations.find(item => item.id === activeId);
    if (listed) return listed;
    const result = conversationSearchResults?.find(item => item.conversation_id === activeId);
    return result ? { id: result.conversation_id, title: result.title, created_at: result.created_at, updated_at: result.created_at } : undefined;
  }, [conversations, conversationSearchResults, activeId]);

  function authenticated(nextUser: User) {
    setUser(nextUser); setReady(true);
  }

  async function logout() {
    try { await api("/api/auth/logout", { method: "POST" }); } catch {}
    clearFeatureTabAvailabilityCache();
    setUser(null); setConversations([]); setMessages([]); setActiveId(null); setView("chat");
  }

  async function startNewChat() {
    if (!user) return;
    setError("");
    try {
      const created = await api<{ id: string; title: string }>("/api/conversations", { method: "POST" });
      setActiveId(created.id); setMessages([]); setView("chat"); setMobileMenu(false); await refreshConversations();
    } catch (err) { setError(err instanceof Error ? err.message : "새 대화를 시작하지 못했습니다."); }
  }

  async function sendMessage(event?: FormEvent) {
    event?.preventDefault();
    const content = draft.trim();
    if (!content || !user || sending) return;
    setSending(true); setError(""); setDraft("");
    const optimistic: Message = { id: `local-${Date.now()}`, role: "user", content, sources: [], created_at: new Date().toISOString() };
    setMessages(prev => [...prev, optimistic]);
    const streamId = `stream-${Date.now()}`;
    let finalMessage: Message | null = null;
    let streamConversationId: string | null = null;
    let streamToolEvents: NonNullable<Message["tool_events"]> = [];
    try {
      await streamApi("/api/chat/stream", { conversation_id: activeId, content, document_ids: selectedDocs }, (name, data) => {
        if (name === "meta") {
          streamConversationId = data.conversation_id;
          setMessages(prev => [...prev, { id: streamId, role: "assistant", content: "", sources: data.sources || [], status: "streaming", created_at: new Date().toISOString(), tool_events: [] }]);
        } else if (name === "delta") {
          setMessages(prev => prev.map(item => item.id === streamId ? { ...item, content: item.content + data.text } : item));
        } else if (name === "clear") {
          const clearEvent = data as ClearEvent;
          if (clearEvent.reason === "tool_round" || clearEvent.reason === "sanitize") setMessages(prev => prev.map(item => item.id === streamId ? { ...item, content: "" } : item));
        } else if (name === "tool_call") {
          const event = { id: data.id || `tool-${Date.now()}`, name: data.name || "unknown_tool", args_summary: data.args_summary, status: "running" };
          streamToolEvents = [...streamToolEvents.filter(item => item.id !== event.id), event];
          setMessages(prev => prev.map(item => item.id === streamId ? { ...item, content: "", tool_events: streamToolEvents } : item));
        } else if (name === "tool_result") {
          const event = data.tool_event || data;
          streamToolEvents = [...streamToolEvents.filter(item => item.id !== event.id), event];
          setMessages(prev => prev.map(item => item.id === streamId ? { ...item, tool_events: streamToolEvents } : item));
        } else if (name === "approval_required") {
          const approval = { approval_id: data.approval_id, kind: data.kind, status: "pending", preview: data.preview };
          streamToolEvents = streamToolEvents.map(item => item.id === data.tool_call_id || item.approval?.approval_id === data.approval_id ? { ...item, status: "approval_pending", approval } : item);
          setMessages(prev => prev.map(item => item.id === streamId ? { ...item, tool_events: streamToolEvents } : item));
        } else if (name === "fallback") {
          setMessages(prev => prev.map(item => item.id === streamId ? { ...item, content: "" } : item));
        } else if (name === "done") {
          finalMessage = { ...data.message, tool_events: data.message?.tool_events || data.tool_events || streamToolEvents };
        }
      });
      if (!finalMessage) throw new Error("응답이 완료되기 전에 연결이 끊어졌습니다.");
      const completedMessage = finalMessage as Message;
      const doneMessage: Message = { ...completedMessage, tool_events: completedMessage.tool_events || streamToolEvents };
      if (streamConversationId && streamConversationId !== activeId) setActiveId(streamConversationId);
      setMessages(prev => [...prev.filter(item => item.id !== optimistic.id && item.id !== streamId), optimistic, doneMessage]);
      await refreshConversations();
      setSelectedDocs([]); await refreshOther();
    } catch (err) {
      setMessages(prev => prev.filter(item => item.id !== optimistic.id && item.id !== streamId)); setDraft(content);
      setError(err instanceof Error ? err.message : "메시지를 보내지 못했습니다.");
    } finally { setSending(false); }
  }

  async function deleteConversation(id: string) {
    if (!user || !window.confirm("이 대화와 메시지를 삭제할까요?")) return;
    try {
      await api(`/api/conversations/${id}`, { method: "DELETE" });
      if (activeId === id) { setActiveId(null); setMessages([]); }
      await refreshConversations();
    } catch (err) { setError(err instanceof Error ? err.message : "대화를 삭제하지 못했습니다."); }
  }

  async function uploadFiles(fileList: FileList | null) {
    if (!user || !fileList?.length) return;
    setError("");
    for (const file of Array.from(fileList)) {
      const body = new FormData(); body.append("file", file);
      const uploadUrl = activeId ? `/api/documents/upload?conversation_id=${encodeURIComponent(activeId)}` : "/api/documents/upload";
      try {
        const uploaded = await api<DocumentItem>(uploadUrl, { method: "POST", body });
        setDocuments(prev => [uploaded, ...prev]); setSelectedDocs(prev => [...prev, uploaded.id]);
      } catch (err) { setError(`${file.name}: ${err instanceof Error ? err.message : "업로드 실패"}`); }
    }
    if (fileInput.current) fileInput.current.value = "";
  }

  async function removeDocument(id: string) {
    if (!user) return;
    try { await api(`/api/documents/${id}`, { method: "DELETE" }); setDocuments(prev => prev.filter(doc => doc.id !== id)); setSelectedDocs(prev => prev.filter(item => item !== id)); }
    catch (err) { setError(err instanceof Error ? err.message : "문서를 삭제하지 못했습니다."); }
  }

  async function addOrUpdateMemory(event: FormEvent) {
    event.preventDefault(); if (!user || !memoryDraft.trim()) return;
    try {
      if (editingMemory) {
        const changed = await api<Memory>(`/api/memories/${editingMemory}`, { method: "PUT", body: JSON.stringify({ content: memoryDraft.trim() }) });
        setMemories(prev => prev.map(item => item.id === changed.id ? changed : item));
      } else {
        const created = await api<Memory>("/api/memories", { method: "POST", body: JSON.stringify({ content: memoryDraft.trim(), source: "사용자 직접 추가" }) });
        setMemories(prev => [created, ...prev]);
      }
      setMemoryDraft(""); setEditingMemory(null);
    } catch (err) { setError(err instanceof Error ? err.message : "기억을 저장하지 못했습니다."); }
  }

  async function deleteMemory(id: string) {
    if (!user) return;
    try { await api(`/api/memories/${id}`, { method: "DELETE" }); setMemories(prev => prev.filter(item => item.id !== id)); }
    catch (err) { setError(err instanceof Error ? err.message : "기억을 삭제하지 못했습니다."); }
  }

  async function toggleMemory(enabled: boolean) {
    if (!user) return;
    try { await api("/api/me/preferences", { method: "PATCH", body: JSON.stringify({ memory_enabled: enabled }) }); setUser(prev => prev ? { ...prev, memory_enabled: enabled } : prev); }
    catch (err) { setError(err instanceof Error ? err.message : "기억 설정을 저장하지 못했습니다."); }
  }

  async function decideMemoryProposal(id: string, decision: "accept" | "reject") {
    if (!user || memoryDecisionBusy) return;
    setMemoryDecisionBusy(id);
    try {
      await api<Memory>(`/api/memories/${id}/${decision}`, { method: "POST" });
      await refreshOther();
    } catch (err) { setError(err instanceof Error ? err.message : "기억 제안을 처리하지 못했습니다."); }
    finally { setMemoryDecisionBusy(null); }
  }

  function openMemorySource(conversationId: string) {
    setQuery(""); setConversationSearchResults(null); setActiveId(conversationId); setView("chat"); setMobileMenu(false);
  }

  async function toggleCalendar() {
    if (!user) return;
    try {
      if (integration?.connected) {
        await api("/api/integrations/google-calendar", { method: "DELETE" });
        await refreshCalendar(); await refreshOther();
      } else {
        const result = await api<{ authorization_url: string }>("/api/integrations/google-calendar/connect", { method: "POST" });
        window.location.assign(result.authorization_url);
      }
    } catch (err) { setError(err instanceof Error ? err.message : "캘린더 연결을 변경하지 못했습니다."); }
  }

  async function proposeEvent(event: FormEvent) {
    event.preventDefault(); if (!user || !eventTitle.trim() || !eventStart || !eventEnd) return;
    try {
      const starts_at = new Date(eventStart).toISOString(); const ends_at = new Date(eventEnd).toISOString();
      await api("/api/calendar/proposals", { method: "POST", body: JSON.stringify({ title: eventTitle.trim(), starts_at, ends_at, notes: eventNotes, provider: "google-calendar", idempotency_key: crypto.randomUUID() }) });
      setEventTitle(""); setEventNotes(""); await refreshCalendar();
    } catch (err) { setError(err instanceof Error ? err.message : "일정 제안을 만들지 못했습니다."); }
  }

  async function handleApproval(id: string, decision: "approve" | "reject") {
    if (!user) return;
    try { await api(`/api/approvals/${id}/${decision}`, { method: "POST" }); await refreshCalendar(); await refreshOther(); }
    catch (err) { setError(err instanceof Error ? err.message : "승인 요청을 처리하지 못했습니다."); }
  }

  async function generateCode(event: FormEvent) {
    event.preventDefault();
    if (!user || !codePrompt.trim() || codeBusy) return;
    setCodeBusy(true); setError("");
    try {
      let answer = "";
      setCodeAnswer(""); setCodeDraft("");
      await streamApi("/api/code/generate/stream", { prompt: codePrompt.trim(), language: codeLanguage }, (name, data) => {
        if (name === "delta") { answer += data.text; setCodeAnswer(answer); }
        else if (name === "done") { answer = data.answer; }
        else if (name === "error") { throw new Error(data.detail || "코드 초안을 만들지 못했습니다."); }
      });
      setCodeAnswer(answer);
      const match = answer.match(/```[^\n]*\n([\s\S]*?)```/);
      setCodeDraft(match?.[1]?.trim() || answer);
      await refreshOther();
    } catch (err) { setError(err instanceof Error ? err.message : "코드 초안을 만들지 못했습니다."); }
    finally { setCodeBusy(false); }
  }

  async function copyCode() {
    if (!codeDraft) return;
    try { await navigator.clipboard.writeText(codeDraft); setError("코드를 클립보드에 복사했습니다."); }
    catch { setError("클립보드에 복사하지 못했습니다. 코드 편집기에서 직접 선택해 복사해 주세요."); }
  }

  function chooseImageModel(id: string) {
    setImageModel(id);
    try { window.localStorage.setItem(IMAGE_MODEL_STORAGE_KEY, id); } catch {}
  }

  async function generateImage(event: FormEvent) {
    event.preventDefault();
    if (!user || !imagePrompt.trim() || imageBusy) return;
    setImageBusy(true); setError("");
    try {
      const result = await api<GeneratedImage>("/api/images/generate", { method: "POST", body: JSON.stringify({ prompt: imagePrompt.trim(), size: "1024x1024", ...(imageModel ? { model: imageModel } : {}) }) });
      const response = await fetchImage(result.url);
      if (!response.ok) throw new Error("생성된 이미지를 불러오지 못했습니다.");
      const preview = URL.createObjectURL(await response.blob());
      setImages(prev => [result, ...prev.filter(item => item.id !== result.id)].slice(0, 12));
      setImagePreviews(prev => ({ ...prev, [result.id]: preview }));
      setImagePrompt(""); await refreshOther();
    } catch (err) { setError(err instanceof Error ? err.message : "그림을 생성하지 못했습니다."); }
    finally { setImageBusy(false); }
  }

  async function deleteImage(image: GeneratedImage) {
    if (!user || imageDeleteBusy) return;
    const confirmed = window.confirm(`이 이미지를 삭제할까요?\n\n${image.prompt}\n\n삭제 후 복구할 수 없습니다.`);
    if (!confirmed) return;
    setImageDeleteBusy(image.id);
    setError("");
    try {
      await api<{ status: string }>(`/api/images/${encodeURIComponent(image.id)}?confirm=true`, { method: "DELETE" });
      const preview = imagePreviews[image.id];
      if (preview) URL.revokeObjectURL(preview);
      setImages(current => current.filter(item => item.id !== image.id));
      setImagePreviews(current => {
        const next = { ...current };
        delete next[image.id];
        return next;
      });
      await refreshOther();
    } catch (err) {
      setError(err instanceof Error ? err.message : "이미지를 삭제하지 못했습니다.");
    } finally {
      setImageDeleteBusy(null);
    }
  }

  async function runOrchestration(event: FormEvent) {
    event.preventDefault();
    if (!user || !orchestratorPrompt.trim() || !orchestratorTargets.length || orchestratorBusy) return;
    setOrchestratorBusy(true); setError(""); setOrchestrationResult(null);
    try {
      const result = await api<OrchestratorRun>("/api/orchestrator/run", {
        method: "POST",
        body: JSON.stringify({ prompt: orchestratorPrompt.trim(), agent_ids: orchestratorTargets }),
      });
      setOrchestrationResult(result);
      await refreshOther();
    } catch (err) { setError(err instanceof Error ? err.message : "작업 위임을 완료하지 못했습니다."); }
    finally { setOrchestratorBusy(false); }
  }

  function toggleOrchestratorTarget(agentId: OrchestratorAgentId) {
    setOrchestratorTargets(current => current.includes(agentId)
      ? current.filter(item => item !== agentId)
      : [...current, agentId]);
  }

  async function exportData() {
    if (!user) return;
    try {
      const data = await api<Record<string, unknown>>("/api/export");
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob); const link = document.createElement("a"); link.href = url; link.download = "personal-agent-export.json"; link.click(); URL.revokeObjectURL(url);
    } catch (err) { setError(err instanceof Error ? err.message : "내보내기에 실패했습니다."); }
  }

  async function deleteAccount() {
    if (!user || !window.confirm("계정과 저장된 대화·문서·기억·일정을 모두 영구 삭제할까요? 이 작업은 되돌릴 수 없습니다.")) return;
    try { await api("/api/account", { method: "DELETE" }); await logout(); }
    catch (err) { setError(err instanceof Error ? err.message : "계정을 삭제하지 못했습니다."); }
  }

  if (!ready) return <div className="boot-screen"><BrandMark /><span>시작하는 중…</span></div>;
  if (!user) return <AuthScreen onAuthenticated={authenticated} />;

  const featureNav = FEATURE_TABS
    .filter(item => featureTabAvailability[item.id])
    .map(item => ({ id: item.id as View, label: item.label, icon: item.icon }));
  const nav = [
    { id: "chat" as View, label: "대화", icon: "chat" },
    { id: "orchestrator" as View, label: "에이전트", icon: "agents" },
    { id: "code" as View, label: "코딩", icon: "code" },
    { id: "images" as View, label: "그림 생성", icon: "image" },
    { id: "memory" as View, label: "기억", icon: "memory" },
    { id: "calendar" as View, label: "일정", icon: "calendar" },
    { id: "schedules" as View, label: "예약·알림", icon: "calendar" },
    ...featureNav,
    { id: "settings" as View, label: "설정", icon: "settings" },
  ];
  const mobileTabs = [
    { id: "chat" as View, label: "대화", icon: "chat" },
    { id: "orchestrator" as View, label: "에이전트", icon: "agents" },
    { id: "calendar" as View, label: "일정", icon: "calendar" },
    { id: "schedules" as View, label: "예약·알림", icon: "calendar" },
    { id: "memory" as View, label: "기억", icon: "memory" },
    ...featureNav,
  ];

  return <main className="app-shell">
    <PwaRegister />
    <aside className={`sidebar ${mobileMenu ? "sidebar-open" : ""}`}>
      <div className="side-brand"><BrandMark /><span>morrow</span><span className="beta-pill">MVP</span><button className="mobile-close icon-button" onClick={() => setMobileMenu(false)} aria-label="메뉴 닫기"><Icon name="close" /></button></div>
      <button className="new-chat" onClick={startNewChat}><Icon name="plus" /><span>새 대화</span><kbd>⌘ K</kbd></button>
      <div className="nav-caption">WORKSPACE</div>
      <nav className="primary-nav" aria-label="주요 메뉴">{nav.map(item => <button key={item.id} className={`nav-item ${view === item.id ? "active" : ""}`} onClick={() => { setView(item.id); setMobileMenu(false); }}><Icon name={item.icon} /><span>{item.label}</span>{item.id === "calendar" && approvals.some(a => a.status === "pending") && <span className="nav-dot" />}</button>)}</nav>
      <div className="conversation-head"><span className="nav-caption">최근 대화</span><button className="icon-button mini" onClick={startNewChat} aria-label="새 대화"><Icon name="plus" /></button></div>
      <form className="conversation-search" onSubmit={event => event.preventDefault()}><Icon name="search" /><input value={query} maxLength={200} onChange={e => setQuery(e.target.value)} placeholder="대화 검색" aria-label="대화 검색" /></form>
      {query.trim().length === 1 && <div className="empty-sidebar">두 글자 이상 입력해 검색하세요.</div>}
      <div className="conversation-list" aria-live="polite">
        {query.trim().length >= 2 ? conversationSearchLoading ? <div className="empty-sidebar">검색 중…</div> : conversationSearchError ? <div className="empty-sidebar" role="status">{conversationSearchError}</div> : conversationSearchResults?.length ? conversationSearchResults.map(result => <button key={`${result.conversation_id}-${result.message_id}`} className={`conversation-search-result ${activeId === result.conversation_id && view === "chat" ? "selected" : ""}`} onClick={() => { setActiveId(result.conversation_id); setView("chat"); setMobileMenu(false); }}><strong>{result.title || "새 대화"}</strong><span>{result.snippet}</span></button>) : <div className="empty-sidebar">검색 결과가 없습니다.</div> : conversations.map(item => <div key={item.id} className={`conversation-row ${activeId === item.id && view === "chat" ? "selected" : ""}`}><button className="conversation-link" onClick={() => { setActiveId(item.id); setView("chat"); setMobileMenu(false); }}>{item.title || "새 대화"}</button><button className="delete-conversation" onClick={() => deleteConversation(item.id)} aria-label={`${item.title} 삭제`}><Icon name="close" /></button></div>)}
        {query.trim().length < 2 && !conversations.length && <div className="empty-sidebar">대화가 아직 없습니다.</div>}
      </div>
      <div className="sidebar-spacer" />
      <div className="sidebar-connector"><div className="connector-icon"><Icon name="calendar" /></div><div><strong>Google Calendar</strong><span>{integration?.connected ? "연결됨" : integration?.configured ? "연결 필요" : "설정 필요"}</span></div><span className={`status-dot ${integration?.connected ? "online" : ""}`} /></div>
      <button className="profile-row" onClick={() => setView("settings")}><div className="avatar">{user.email.slice(0, 1).toUpperCase()}</div><div className="profile-text"><strong>{user.email}</strong><span>개인 작업 공간</span></div><span className="profile-more">···</span></button>
    </aside>
    {mobileMenu && <button className="sidebar-scrim" onClick={() => setMobileMenu(false)} aria-label="메뉴 닫기" />}

    <section className="main-area">
      <header className="topbar"><button className="mobile-menu-button icon-button" onClick={() => setMobileMenu(true)} aria-label="전체 메뉴"><span className="hamburger">☰</span></button><div className="breadcrumb"><span>개인 공간</span><span className="crumb-sep">/</span><strong>{nav.find(item => item.id === view)?.label}</strong></div><div className="topbar-right"><span className={`system-status ${health?.status === "ok" ? "" : "status-warning"}`}><i />{health?.status === "ok" ? (health.is_mock ? "모의 API 연결됨" : health.model_configured ? "AI 연결됨" : "데모 모드") : "API 연결 확인"}</span><button className="topbar-new-chat icon-button" onClick={startNewChat} aria-label="새 대화"><Icon name="plus" /></button><button className="top-avatar" onClick={() => setView("settings")} title="설정">{user.email.slice(0, 1).toUpperCase()}</button></div></header>
      {error && <div className="toast-error" role="alert"><span>{error}</span><button className="icon-button" onClick={() => setError("")} aria-label="오류 닫기"><Icon name="close" /></button></div>}
      <div className="content-area">
        {view === "chat" && <section className={`chat-workspace ${messages.length ? "has-messages" : ""}`}>
          {messages.length === 0 ? <div className="welcome-block"><div className="welcome-mark"><BrandMark /></div><div className="eyebrow">YOUR DAY, IN ONE PLACE</div><h1>오늘은 무엇부터 시작할까요?</h1><p>계획부터 문서 정리까지, 필요한 일을 한 대화에서.</p><div className="suggestion-grid">
            <button onClick={() => setDraft("요즘 생성형 AI의 최신 주요 동향을 출처와 함께 검색해줘.")}><span className="suggestion-icon violet">⌕</span><span><strong>최신 정보 조사</strong><small>출처가 표시된 웹 검색</small></span><Icon name="arrow" /></button>
            <button onClick={() => fileInput.current?.click()}><span className="suggestion-icon blue">▤</span><span><strong>문서 요약</strong><small>PDF·텍스트 파일 이해</small></span><Icon name="arrow" /></button>
            <button onClick={() => { setView("calendar"); if (!integration?.connected) setError(integration?.configured ? "Google Calendar를 먼저 연결해 주세요." : "Google OAuth 설정이 필요합니다."); }}><span className="suggestion-icon green">◷</span><span><strong>일정 정리</strong><small>승인 후 일정 반영</small></span><Icon name="arrow" /></button>
            <button onClick={() => setView("memory")}><span className="suggestion-icon amber">✳</span><span><strong>나에 대해 기억하기</strong><small>직접 확인하고 관리</small></span><Icon name="arrow" /></button>
          </div></div> : <div className="message-scroll"><div className="thread-heading"><span className="thread-kicker">대화</span><h2>{activeConversation?.title || "새 대화"}</h2></div><ContextCompaction conversationId={activeId} />{messages.map(message => <article key={message.id} className={`message-row ${message.role}`}><div className={`message-avatar ${message.role}`}>{message.role === "assistant" ? <BrandMark /> : user.email.slice(0, 1).toUpperCase()}</div><div className="message-body"><div className="message-meta"><strong>{message.role === "assistant" ? "morrow" : "나"}</strong><time>{formatDate(message.created_at, { hour: "2-digit", minute: "2-digit" })}</time></div><div className={`message-content ${message.role === "assistant" ? "markdown-content" : ""}`}>{message.role === "assistant" ? <MarkdownMessage content={message.content} /> : message.content}</div><UsedMemories memoryIds={message.memory_ids} memories={memories} /><ToolActivity events={message.tool_events} />{message.sources?.length > 0 && <div className="sources-block"><div className="sources-title">참고한 출처 <span>{message.sources.length}</span></div><div className="source-list">{message.sources.map((source, index) => <a key={`${source.url || source.document_id}-${index}`} href={source.url || (source.document_id ? `#document-${source.document_id}` : undefined)} target={source.url ? "_blank" : undefined} rel="noreferrer" className="source-card"><span className="source-number">{source.index || index + 1}</span><span><strong>{source.title}</strong>{source.suspected_injection && <small className="tool-event-warning" role="status">외부 내용에 지시문 의심</small>}<small>{source.page ? `p.${source.page} · ` : ""}{source.chunk_number ? `문단 ${source.chunk_number} · ` : ""}{source.url || source.snippet || "업로드한 문서"}</small></span><Icon name="arrow" /></a>)}</div></div>}</div></article>)}{sending && !messages.some(item => item.status === "streaming" && item.content) && <div className="typing-row"><div className="message-avatar assistant"><BrandMark /></div><div className="typing-dots"><i /><i /><i /><span>응답을 준비하고 있어요</span></div></div>}<div ref={bottomRef} /></div>}
          <div className="composer-wrap"><div className="composer-hint"><span className="hint-dot" /> 외부 작업은 미리 확인하고 승인한 뒤에만 실행돼요.</div><form className="composer" onSubmit={sendMessage}>
            {selectedDocs.length > 0 && <div className="selected-files">{documents.filter(doc => selectedDocs.includes(doc.id)).map(doc => <span className="file-chip" key={doc.id}><span className="file-chip-dot" />{doc.file_name}<button type="button" onClick={() => setSelectedDocs(prev => prev.filter(id => id !== doc.id))} aria-label="첨부 해제"><Icon name="close" /></button></span>)}</div>}
            <textarea value={draft} onChange={e => setDraft(e.target.value)} onKeyDown={e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); void sendMessage(); } }} placeholder="무엇이든 물어보세요…" rows={2} aria-label="메시지 입력" />
            <div className="composer-actions"><div className="compose-tools"><button type="button" className="tool-button" onClick={() => fileInput.current?.click()} title="파일 첨부"><Icon name="clip" /><span>파일 첨부</span></button><span className="composer-separator" /><span className="compose-note">Shift + Enter로 줄 바꿈</span></div><button className="send-button" disabled={!draft.trim() || sending} aria-label="메시지 보내기"><Icon name="send" /></button></div>
          </form><input ref={fileInput} className="hidden-input" type="file" multiple accept=".pdf,.txt,.md,.csv,.json,.docx,.png,.jpg,.jpeg,.webp,.gif" onChange={e => void uploadFiles(e.target.files)} /><div className="composer-disclaimer">AI 응답은 부정확할 수 있습니다. 중요한 내용은 출처를 확인해 주세요.</div></div>
        </section>}

        {view === "code" && <section className="page-panel">
          <div className="page-heading"><div><div className="eyebrow">CODE WORKSPACE</div><h1>코딩</h1><p>요구사항을 코드 초안으로 바꾸고, 편집한 뒤 복사해 프로젝트에 붙여 넣으세요.</p></div><span className="page-icon code-icon"><Icon name="code" /></span></div>
          <div className="info-banner"><span className="info-mark">i</span><p><strong>안전한 초안 작업</strong> 생성된 코드는 여기서 실행하지 않습니다. 실행 전 직접 검토하고 프로젝트에서 테스트하세요. 현재 연결이 모의 모델이면 결과도 데모 수준일 수 있습니다.</p></div>
          <form className="code-request-form" onSubmit={generateCode}>
            <label className="field-label">언어<select value={codeLanguage} onChange={e => setCodeLanguage(e.target.value)}><option value="python">Python</option><option value="javascript">JavaScript</option><option value="typescript">TypeScript</option><option value="html">HTML</option><option value="css">CSS</option><option value="sql">SQL</option><option value="bash">Bash</option><option value="go">Go</option><option value="rust">Rust</option></select></label>
            <label className="field-label">무엇을 만들거나 고칠까요?<textarea value={codePrompt} onChange={e => setCodePrompt(e.target.value)} placeholder="예: CSV 파일을 읽어 이메일 도메인별 사용자 수를 집계하는 Python 스크립트를 만들어줘." rows={4} maxLength={8000} /></label>
            <div className="form-footer"><span>{health?.model_configured ? `모델: ${health.provider_name || "연결됨"}` : "코드 생성에는 서버 모델 설정이 필요합니다."}</span><button className="primary-btn" disabled={!codePrompt.trim() || !health?.model_configured || codeBusy}>{codeBusy ? "초안 만드는 중…" : "코드 초안 만들기"}<Icon name="arrow" /></button></div>
          </form>
          {codeAnswer && <div className="code-result"><div className="section-title-row"><div><h2>응답</h2><span>편집 가능한 초안</span></div><button className="secondary-btn" onClick={() => void copyCode()}>코드 복사</button></div><pre className="code-explanation">{codeAnswer}</pre><label className="field-label">편집기<textarea className="code-editor" value={codeDraft} onChange={e => setCodeDraft(e.target.value)} spellCheck={false} /></label></div>}
          {approvals.some(item => item.kind === "code.run" && ["pending", "processing", "failed", "expired", "approved"].includes(item.status)) && <section aria-labelledby="sandbox-approvals-title"><div className="section-title-row pending-title"><div><h2 id="sandbox-approvals-title">코드 실행 승인</h2><span>실행할 코드와 격리 제한을 확인하고, 승인한 실행 결과를 여기서 확인합니다.</span></div></div>{approvals.filter(item => item.kind === "code.run" && ["pending", "processing", "failed", "expired", "approved"].includes(item.status)).map(item => <SandboxApprovalPreview key={item.id} item={item} onDecision={(id, decision) => void handleApproval(id, decision)} />)}</section>}
        </section>}

        {view === "images" && <section className="page-panel">
          <div className="page-heading"><div><div className="eyebrow">IMAGE STUDIO</div><h1>그림 생성</h1><p>텍스트 설명으로 이미지를 만들고 이 계정의 저장된 결과를 확인합니다.</p></div><span className="page-icon image-icon"><Icon name="image" /></span></div>
          <form className="image-prompt-form" onSubmit={generateImage}><label className="field-label">그림 설명<textarea value={imagePrompt} onChange={e => setImagePrompt(e.target.value)} placeholder="예: 새벽의 서울 골목, 비에 젖은 네온사인, 따뜻한 시네마틱 일러스트" rows={4} maxLength={2000} /></label>{imageModels.length > 0 && <label className="field-label">그림 모델<select value={imageModel} onChange={e => chooseImageModel(e.target.value)} disabled={imageBusy}>{imageModels.map(model => <option key={model.id} value={model.id}>{imageModelLabel(model)}</option>)}</select></label>}{imageBusy && <ImageProgress model={imageModels.find(model => model.id === imageModel)} elapsed={imageElapsed} />}<div className="form-footer"><span>{health?.image_generation_configured ? "이미지 API 설정됨 · 생성 요청 시 외부 API 요금이 발생할 수 있습니다." : "이미지 API 자격증명을 설정하면 생성할 수 있습니다."}</span><button className="primary-btn" disabled={!imagePrompt.trim() || !health?.image_generation_configured || imageBusy}>{imageBusy ? "그림 생성 중…" : "그림 생성"}<Icon name="image" /></button></div></form>
          {!health?.image_generation_configured && <div className="info-banner"><span className="info-mark">i</span><p><strong>설정이 필요합니다</strong> 백엔드에 IMAGE_API_KEY를 설정하세요. 제공자에 따라 IMAGE_API_BASE와 IMAGE_MODEL도 지정할 수 있습니다. 자격증명이 없으면 이 앱은 이미지 API를 호출하지 않습니다.</p></div>}
          <div className="section-title-row"><div><h2>저장된 그림</h2><span>{images.length}개</span></div></div>
          {images.length ? <div className="generated-image-grid">{images.map(image => <article className="generated-image-card" key={image.id}>{imagePreviews[image.id] ? <img src={imagePreviews[image.id]} alt={image.prompt} /> : <div className="image-placeholder">미리보기를 불러오는 중…</div>}<p>{image.prompt}</p><div className="generated-image-actions">{imagePreviews[image.id] && <a className="text-button" href={imagePreviews[image.id]} download={`generated-${image.id}.png`}>다운로드</a>}<button type="button" className="image-delete-button" disabled={imageDeleteBusy !== null} aria-label={`삭제: ${image.prompt}`} onClick={() => void deleteImage(image)}>{imageDeleteBusy === image.id ? "삭제 중…" : "삭제"}</button></div></article>)}</div> : <div className="empty-state compact"><div className="empty-state-icon"><Icon name="image" /></div><strong>아직 생성한 그림이 없습니다</strong><span>이미지 제공자를 설정한 뒤 설명을 입력해 보세요.</span></div>}
        </section>}

        {view === "memory" && <section className="page-panel">
          <div className="page-heading"><div><div className="eyebrow">PERSONAL CONTEXT</div><h1>내 기억</h1><p>직접 저장한 기억과 AI 제안을 검토하고 관리합니다. 제안은 수락해야 답변에 사용됩니다.</p></div><span className="page-icon memory-icon"><Icon name="memory" /></span></div>
          <div className="settings-card memory-toggle-card"><div className="settings-card-copy"><strong>기억 사용</strong><span>{user.memory_enabled ? "대화에서 저장된 기억을 참고합니다." : "꺼져 있어 저장된 기억을 답변에 사용하지 않습니다."}</span></div><button role="switch" aria-checked={user.memory_enabled} className={`toggle ${user.memory_enabled ? "on" : ""}`} onClick={() => void toggleMemory(!user.memory_enabled)}><span /></button></div>
          <div className="section-title-row"><div><h2>제안된 기억</h2><span>{proposedMemories.length}개</span></div><span className="subtle-label">수락 전에는 답변에 사용되지 않습니다</span></div>
          {proposedMemories.length ? <div className="memory-list">{proposedMemories.map(memory => <article className="memory-item" key={memory.id}><div className="memory-symbol"><Icon name="memory" /></div><div className="memory-copy"><p>{memory.content}</p><span>{memory.source} · {formatDate(memory.created_at, { year: "numeric", month: "short", day: "numeric" })}</span>{memory.source_conversation_id && <button type="button" className="text-button" onClick={() => openMemorySource(memory.source_conversation_id!)}>출처 대화 보기</button>}</div><div className="memory-actions"><button type="button" className="text-button" disabled={memoryDecisionBusy !== null} onClick={() => void decideMemoryProposal(memory.id, "accept")}>{memoryDecisionBusy === memory.id ? "처리 중…" : "수락"}</button><button type="button" className="text-button danger-text" disabled={memoryDecisionBusy !== null} onClick={() => void decideMemoryProposal(memory.id, "reject")}>거절</button></div></article>)}</div> : <div className="empty-state compact"><div className="empty-state-icon"><Icon name="memory" /></div><strong>아직 제안된 기억이 없어요</strong><span>자동 기억 제안이 켜져 있을 때 메시지에서 기억 후보를 만들 수 있습니다.</span></div>}
          <div className="section-title-row"><div><h2>저장된 기억</h2><span>{memories.length}개</span></div><span className="subtle-label">민감한 정보는 저장하지 마세요</span></div>
          <form className="memory-form" onSubmit={addOrUpdateMemory}><label className="visually-hidden" htmlFor="memory-input">기억 내용</label><input id="memory-input" value={memoryDraft} onChange={e => setMemoryDraft(e.target.value)} placeholder="예: 답변은 한국어로 간결하게 해줘" maxLength={2000} /><button className="primary-btn" disabled={!memoryDraft.trim()}>{editingMemory ? "수정 저장" : "기억 추가"}</button>{editingMemory && <button type="button" className="text-button" onClick={() => { setEditingMemory(null); setMemoryDraft(""); }}>취소</button>}</form>
          {memories.length ? <div className="memory-list">{memories.map(memory => <article className="memory-item" key={memory.id}><div className="memory-symbol"><Icon name="memory" /></div><div className="memory-copy"><p>{memory.content}</p><span>{memory.source} · {formatDate(memory.updated_at, { year: "numeric", month: "short", day: "numeric" })}</span></div><div className="memory-actions"><button className="text-button" onClick={() => { setEditingMemory(memory.id); setMemoryDraft(memory.content); }}>수정</button><button className="text-button danger-text" onClick={() => void deleteMemory(memory.id)}>삭제</button></div></article>)}</div> : <div className="empty-state"><div className="empty-state-icon"><Icon name="memory" /></div><strong>아직 저장된 기억이 없어요</strong><span>원하는 응답 방식이나 반복적으로 참고할 맥락을 추가해 보세요.</span></div>}
          <div className="info-banner"><span className="info-mark">i</span><p><strong>사용자 통제</strong> 기억 기능을 끄면 저장된 기억이 삭제되지는 않지만 AI 답변에 사용되지 않습니다. 목록에서 개별 삭제할 수 있습니다.</p></div>
        </section>}

        {view === "calendar" && <section className="page-panel">
          <div className="page-heading"><div><div className="eyebrow">APPROVED ACTIONS</div><h1>일정</h1><p>Google 기본 캘린더를 읽고, 여기서 확인·승인한 일정만 생성합니다.</p></div><span className="page-icon calendar-icon"><Icon name="calendar" /></span></div>
          <div className={`integration-banner ${integration?.connected ? "connected" : ""}`}><div className="integration-badge"><Icon name="calendar" /></div><div className="integration-copy"><div><strong>{integration?.name || "Google Calendar"}{!integration?.connected && <span className="demo-tag">{integration?.configured ? "연결 전" : "설정 필요"}</span>}</strong><p>{integration?.notice || "Google Cloud OAuth 설정을 완료하면 연결할 수 있습니다."}</p><small>권한 범위: Google Calendar 일정 조회·관리</small></div></div><button className={integration?.connected ? "secondary-btn" : "primary-btn"} disabled={!integration?.connected && !integration?.configured} onClick={() => void toggleCalendar()}>{integration?.connected ? "연결 해제" : integration?.configured ? "Google 연결" : "설정 필요"}</button></div>
          {approvals.some(item => ["pending", "processing", "failed", "expired"].includes(item.status)) && <section aria-labelledby="pending-approvals-title"><div className="section-title-row pending-title"><div><h2 id="pending-approvals-title">승인 및 요청 상태</h2><span>대기 중인 요청은 여기서 승인하거나 거절하고, 처리 중·실패·만료 요청의 상태도 확인할 수 있습니다.</span></div></div>{approvals.filter(item => ["pending", "processing", "failed", "expired"].includes(item.status)).map(item => <ApprovalCard key={item.id} item={item} onDecision={(id, decision) => void handleApproval(id, decision)} />)}</section>}
          {integration?.connected ? <>
            <div className="section-title-row"><div><h2>새 일정 제안</h2><span>승인 전에는 캘린더가 바뀌지 않습니다.</span></div></div>
            <form className="event-form" onSubmit={proposeEvent}><div className="form-grid"><label className="field-label">일정 이름<input required value={eventTitle} onChange={e => setEventTitle(e.target.value)} placeholder="예: 치과 정기 검진" /></label><label className="field-label">시작<input required type="datetime-local" value={eventStart} onChange={e => setEventStart(e.target.value)} /></label><label className="field-label">종료<input required type="datetime-local" value={eventEnd} onChange={e => setEventEnd(e.target.value)} /></label><label className="field-label">메모 (선택)<input value={eventNotes} onChange={e => setEventNotes(e.target.value)} placeholder="위치, 준비물 등" /></label></div><div className="form-footer"><span>시간대는 현재 기기 설정을 사용합니다.</span><button className="primary-btn" disabled={!eventTitle.trim() || !eventStart || !eventEnd}>미리보기 요청 <Icon name="arrow" /></button></div></form>
            <div className="section-title-row"><div><h2>캘린더 일정</h2><span>{events.length}개</span></div></div>{events.length ? <div className="event-list">{events.map(item => <article className="event-item" key={item.id}><div className="event-date"><strong>{new Intl.DateTimeFormat("ko-KR", { day: "2-digit" }).format(new Date(item.starts_at))}</strong><span>{new Intl.DateTimeFormat("ko-KR", { month: "short" }).format(new Date(item.starts_at))}</span></div><div className="event-copy"><strong>{item.title}</strong><span>{formatDate(item.starts_at)} – {formatDate(item.ends_at, { hour: "2-digit", minute: "2-digit" })}</span>{item.notes && <small>{item.notes}</small>}</div><span className="event-verified"><Icon name="check" /> 확인됨</span></article>)}</div> : <div className="empty-state compact"><div className="empty-state-icon"><Icon name="calendar" /></div><strong>아직 등록된 일정이 없습니다</strong><span>위에서 일정을 제안한 후 승인하면 여기에 표시됩니다.</span></div>}
          </> : <div className="connect-empty"><span className="connect-empty-icon"><Icon name="calendar" /></span><h2>{integration?.configured ? "Google Calendar를 연결하세요" : "Google OAuth 설정이 필요합니다"}</h2><p>{integration?.configured ? "연결을 누르면 Google 승인 화면으로 이동합니다. OAuth 범위와 계정은 Google에서 직접 확인할 수 있습니다." : "서버에 GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI, GOOGLE_TOKEN_ENCRYPTION_KEY를 설정한 뒤 연결할 수 있습니다."}</p><button className="primary-btn" disabled={!integration?.configured} onClick={() => void toggleCalendar()}>{integration?.configured ? "Google 연결" : "설정 필요"}</button></div>}
          <div className="info-banner"><span className="info-mark">i</span><p><strong>외부 변경 승인</strong> Google 일정 생성은 이 화면에서 내용을 확인하고 명시적으로 승인한 뒤에만 진행됩니다. 연결 전에는 계정 승인이나 API 요청을 시작하지 않습니다.</p></div>
        </section>}

        {view === "settings" && <section className="page-panel">
          <div className="page-heading"><div><div className="eyebrow">CONTROL & PRIVACY</div><h1>설정</h1><p>계정, 데이터, 연결 상태를 관리합니다.</p></div><span className="page-icon settings-icon"><Icon name="settings" /></span></div>
          <div className="settings-section"><div className="section-title-row"><div><h2>계정</h2><span>개인 작업 공간</span></div></div><div className="settings-card account-card"><div className="avatar large">{user.email.slice(0, 1).toUpperCase()}</div><div className="settings-card-copy"><strong>{user.email}</strong><span>이 서버의 개인 작업 공간에 저장됩니다.</span></div><button className="secondary-btn" onClick={() => void logout()}>로그아웃</button></div></div>
          <div className="settings-section"><div className="section-title-row"><div><h2>데이터 및 개인정보</h2><span>저장된 데이터를 직접 관리하세요.</span></div></div><div className="settings-card action-card"><div className="action-symbol export-symbol">↓</div><div className="settings-card-copy"><strong>내 데이터 내보내기</strong><span>대화, 문서 텍스트, 기억, 로컬 일정의 JSON 사본을 다운로드합니다.</span></div><button className="secondary-btn" onClick={() => void exportData()}>JSON 다운로드</button></div><div className="settings-card action-card"><div className="action-symbol delete-symbol"><Icon name="close" /></div><div className="settings-card-copy"><strong>계정 및 모든 데이터 삭제</strong><span>저장된 자료를 영구 삭제합니다. 되돌릴 수 없습니다.</span></div><button className="danger-btn" onClick={() => void deleteAccount()}>계정 삭제</button></div></div>
          <div className="settings-section"><div className="section-title-row"><div><h2>연결된 도구</h2><span>도구 권한은 언제든 해제할 수 있습니다.</span></div></div><div className="settings-card integration-setting"><div className="integration-badge"><Icon name="calendar" /></div><div className="settings-card-copy"><strong>Google Calendar</strong><span>{integration?.connected ? "연결됨 · 승인 후 일정 조회 / 생성" : integration?.configured ? "OAuth 설정됨 · 계정 연결 필요" : "OAuth 자격증명 설정 필요"}</span></div><button className="secondary-btn" disabled={!integration?.connected && !integration?.configured} onClick={() => void toggleCalendar()}>{integration?.connected ? "연결 해제" : integration?.configured ? "연결" : "설정 필요"}</button></div></div>
          <PushSettings />
          <McpSettings />
          <div className="settings-section"><div className="section-title-row"><div><h2>최근 활동</h2><span>최근 30건의 계정 작업 · 민감 내용은 기록하지 않습니다.</span></div></div><div className="audit-list">{audit.slice(0, 10).map(item => <div key={item.id} className="audit-item"><span className="audit-indicator" /><div><strong>{auditLabel(item.action)}</strong><span>{formatDate(item.created_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span></div></div>)}{audit.length === 0 && <div className="muted small-pad">아직 기록이 없습니다.</div>}</div></div>
          <div className="runtime-note"><span className="runtime-dot" />API {health?.status === "ok" ? "정상" : "확인 필요"}<span className="runtime-separator">·</span>{health?.is_mock ? `모의 제공자: ${health.provider_name || "로컬 모의 API"}` : health?.model_configured ? "모델 제공자 연결됨" : "데모 응답 모드"}<span className="runtime-separator">·</span>SQLite 로컬 저장</div>
        </section>}
        {view === "schedules" && <SchedulesPanel />}
        {view === "orchestrator" && <AgentWorkspace
          prompt={orchestratorPrompt}
          targets={orchestratorTargets}
          busy={orchestratorBusy}
          result={orchestrationResult}
          onPromptChange={setOrchestratorPrompt}
          onToggleTarget={toggleOrchestratorTarget}
          onRun={runOrchestration}
        />}
        {view === "tasks" && featureTabAvailability.tasks && <TasksPanel />}
        {view === "topics" && featureTabAvailability.topics && <TopicsPanel />}
        {view === "metrics" && featureTabAvailability.metrics && <MetricsPanel role={user.role ?? "admin"} />}
      </div>
      <nav className="mobile-tab-bar" aria-label="빠른 메뉴">
        {mobileTabs.map(item => <button type="button" key={item.id} className={`mobile-tab ${view === item.id ? "active" : ""}`} onClick={() => { setView(item.id); setMobileMenu(false); }}><Icon name={item.icon} /><span>{item.label}</span></button>)}
        <button type="button" className={`mobile-tab ${mobileMenu ? "active" : ""}`} onClick={() => setMobileMenu(true)} aria-label="전체 메뉴"><span className="mobile-more-icon">···</span><span>전체</span></button>
      </nav>
    </section>
  </main>;
}

function auditLabel(action: string) {
  const labels: Record<string, string> = {
    "account.created": "계정 생성", "auth.login": "로그인", "auth.logout": "로그아웃", "chat.completed": "대화 응답 완료",
    "document.uploaded": "문서 업로드", "document.deleted": "문서 삭제", "memory.created": "기억 추가", "memory.updated": "기억 수정", "memory.deleted": "기억 삭제",
    "memory.preference_changed": "기억 설정 변경", "integration.connected": "도구 연결", "integration.disconnected": "도구 연결 해제",
    "approval.requested": "일정 승인 요청", "approval.executed": "승인된 일정 생성", "approval.rejected": "일정 제안 거절", "conversation.deleted": "대화 삭제",
    "code.generated": "코드 초안 생성", "image.generated": "그림 생성", "orchestrator.completed": "에이전트 작업 위임",
  };
  return labels[action] || action;
}
