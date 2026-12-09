export const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "").replace(/\/$/, "");

export type User = { id: string; email: string; memory_enabled: boolean; role?: string };
export type Conversation = { id: string; title: string; created_at: string; updated_at: string };
export type ConversationSearchResult = { conversation_id: string; title: string; message_id: string; role: "user" | "assistant"; snippet: string; created_at: string; score: number };
export type Source = { kind: "web" | "document"; index?: number; title: string; url?: string; snippet?: string; document_id?: string; page?: number | null; chunk_number?: number; suspected_injection?: boolean };
export type ToolApprovalPreview = { label?: string; requires_review?: boolean } & Record<string, unknown>;
export type ToolEvent = {
  id: string;
  name: string;
  suspected_injection?: boolean;
  args_summary?: string;
  ok?: boolean;
  summary?: string;
  status?: string;
  step?: number;
  index?: number;
  approval?: { approval_id: string; kind?: string; status?: string; preview?: ToolApprovalPreview };
};
export type ClearEvent = { step: number; reason: "tool_round" | "sanitize" };
export type Message = { id: string; role: "user" | "assistant"; content: string; sources: Source[]; memory_ids?: string[]; status?: string; created_at: string; tool_events?: ToolEvent[]; tool_records?: Record<string, unknown>[] };
export type DocumentItem = { id: string; file_name: string; mime_type: string; size_bytes: number; extracted_chars?: number; index_status?: "pending" | "ready" | "failed"; indexed_at?: string | null; created_at: string };
export type Memory = { id: string; content: string; source: string; created_at: string; updated_at: string; kind: "fact" | "preference" | "task"; status: "active" | "proposed" | "archived"; source_message_id: string | null; source_conversation_id?: string | null; last_used_at: string | null; use_count: number };
export type CalendarEvent = { id: string; title: string; starts_at: string; ends_at: string; notes: string; created_at: string };
export type ApprovalPayload = {
  title?: string;
  starts_at?: string;
  ends_at?: string;
  notes?: string;
  content?: string;
  prompt?: string;
  model?: string;
  size?: string;
  destination?: string;
  reversible?: boolean;
} & Record<string, unknown>;
export type Approval = { id: string; kind: string; status: "pending" | "processing" | "approved" | "rejected" | "failed" | "expired"; payload: ApprovalPayload; result?: { message?: string; detail?: string } & Record<string, unknown>; created_at: string; updated_at?: string; tool_call_id?: string | null; conversation_id?: string | null; expires_at?: string | null; influenced_by_untrusted?: boolean };
export type Integration = { provider: string; name: string; connected: boolean; configured?: boolean; scopes: string[]; is_demo: boolean; notice: string; updated_at?: string | null };
export type GeneratedImage = { id: string; prompt: string; url: string; created_at: string; size?: string; model?: string };
export type ImageModelInfo = { id: string; name: string; hint: string | null; eta_seconds: number | null; default: boolean };
export type ImageModelList = { default: string; models: ImageModelInfo[]; timeout_seconds: number };
export const IMAGE_MODEL_STORAGE_KEY = "morrow.imageModel";
/** "FLUX.2 Klein (기본, 균형 잡힌 품질, 약 20초)" style label for the model dropdown. */
export function imageModelLabel(model: ImageModelInfo): string {
  const notes = [model.default ? "기본" : null, model.hint].filter(Boolean).join(", ");
  return notes ? `${model.name} (${notes})` : model.name;
}
export type AuditItem = { id: string; action: string; details: Record<string, unknown>; created_at: string };
export type OrchestratorAgentId = "calendar" | "code" | "image";
export type OrchestratorAgent = {
  id: OrchestratorAgentId;
  name: string;
  status: "completed";
  summary: string;
  preview: string;
  requires_approval?: boolean;
  execution_enabled?: boolean;
  generation_requested?: boolean;
  external_action_performed: boolean;
  prompt_preview?: string;
};
export type OrchestratorRun = {
  run_id: string;
  created_at: string;
  mode: "mock";
  delegation: "parallel";
  side_effects: false;
  summary: string;
  agents: OrchestratorAgent[];
};

function csrfToken(): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(/(?:^|;\s*)morrow_csrf=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : null;
}

function requestHeaders(init: RequestInit): Headers {
  const headers = new Headers(init.headers);
  const csrf = csrfToken();
  if (csrf) headers.set("X-CSRF-Token", csrf);
  return headers;
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = requestHeaders(init);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(`${API_BASE}${path}`, { ...init, headers, credentials: "same-origin", cache: "no-store" });
  if (!response.ok) {
    let message = `요청에 실패했습니다 (${response.status})`;
    try {
      const data = await response.json();
      message = data.detail || message;
    } catch {}
    throw new Error(message);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export async function streamApi(
  path: string,
  body: unknown,
  onEvent: (event: string, data: any) => void,
): Promise<void> {
  const headers = requestHeaders({ headers: { "Content-Type": "application/json", Accept: "text/event-stream" } });
  const response = await fetch(`${API_BASE}${path}`, { method: "POST", headers, body: JSON.stringify(body), credentials: "same-origin", cache: "no-store" });
  if (!response.ok || !response.body) {
    let message = `요청에 실패했습니다 (${response.status})`;
    try {
      const data = await response.json();
      message = data.detail || message;
    } catch {}
    throw new Error(message);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const dispatch = (block: string) => {
    let event = "message";
    const dataLines: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    if (dataLines.length) onEvent(event, JSON.parse(dataLines.join("\n")));
  };
  for (;;) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) >= 0) {
      dispatch(buffer.slice(0, boundary));
      buffer = buffer.slice(boundary + 2);
    }
    if (done) break;
  }
  if (buffer.trim()) dispatch(buffer);
}

export async function fetchImage(path: string): Promise<Response> {
  return fetch(`${API_BASE}${path}`, { credentials: "same-origin", headers: requestHeaders({}), cache: "no-store" });
}

export function formatDate(value: string, options?: Intl.DateTimeFormatOptions) {
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return value;
  return new Intl.DateTimeFormat("ko-KR", options || { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
}

export function formatBytes(size: number) {
  return size < 1024 * 1024 ? `${Math.max(1, Math.round(size / 1024))} KB` : `${(size / 1024 / 1024).toFixed(1)} MB`;
}

export type ScheduleRun = {
  id: string;
  status: "running" | "completed" | "failed" | "skipped";
  conversation_id?: string | null;
  error?: string | null;
  scheduled_for: string;
  started_at?: string | null;
  finished_at?: string | null;
};
export type Schedule = {
  id: string;
  user_id: string;
  name: string;
  prompt: string;
  cron_expr: string | null;
  run_at: string | null;
  timezone: string;
  enabled: boolean;
  last_run_at: string | null;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
  runs?: ScheduleRun[];
};
export type ScheduleNotification = {
  id: string;
  schedule_id: string;
  schedule_run_id: string | null;
  title: string;
  body: string;
  conversation_id: string | null;
  read_at: string | null;
  created_at: string;
};

export type PushConfig = {
  enabled?: boolean;
  active?: boolean;
  public_key?: string | null;
  vapid_public_key?: string | null;
};

export type PushSubscriptionPayload = {
  endpoint: string;
  keys: { p256dh: string; auth: string };
};

export type BackgroundTask = {
  id: string;
  conversation_id: string | null;
  title: string;
  prompt: string;
  status: "queued" | "running" | "waiting" | "completed" | "failed" | "canceled";
  waiting_reason: string | null;
  result_text: string | null;
  error: string | null;
  attempt: number;
  steered_count: number;
  cancel_requested: boolean;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  finished_at: string | null;
  events?: { seq: number; kind: string; message: string; data: Record<string, unknown>; created_at: string }[];
};

export type MemoryTopic = {
  id: string;
  name: string;
  summary: string;
  status: "active" | "archived";
  source: string;
  fact_count: number;
  created_at: string;
  updated_at: string;
};

export type AdminMetrics = {
  range?: string | null;
  calls?: number | null;
  latency?: { p50_ms?: number | null; p95_ms?: number | null } | null;
  ttft?: { p50_ms?: number | null; p95_ms?: number | null } | null;
  token_usage?: { calls_with_usage?: number | null; prompt_tokens_total?: number | null; completion_tokens_total?: number | null } | null;
  error_rate?: number | null;
  model_purpose?: Record<string, number> | null;
  search_providers?: Record<string, { calls?: number | null; latency?: { p50_ms?: number | null; p95_ms?: number | null } | null; error_rate?: number | null }> | null;
  tools?: Record<string, { calls?: number | null; successes?: number | null; success_rate?: number | null; statuses?: Record<string, number> | null }> | null;
};
