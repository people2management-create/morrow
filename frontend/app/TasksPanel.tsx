"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { api, formatDate, type BackgroundTask } from "@/lib/api";
import "./tasks.css";

type TaskEvent = NonNullable<BackgroundTask["events"]>[number];
type TaskStatus = BackgroundTask["status"];

const POLL_INTERVAL_MS = 5_000;
const STATUS_LABELS: Record<TaskStatus, string> = {
  queued: "대기 중",
  running: "진행 중",
  waiting: "확인 필요",
  completed: "완료",
  failed: "실패",
  canceled: "취소됨",
};
const EVENT_LABELS: Record<string, string> = {
  queued: "대기열 등록",
  started: "작업 시작",
  progress: "진행 상황",
  steer: "추가 지시",
  steer_applied: "지시 반영",
  waiting: "확인 대기",
  completed: "작업 완료",
  failed: "작업 실패",
  canceled: "작업 취소",
  note: "안내",
};

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function isActive(status: TaskStatus): boolean {
  return status === "queued" || status === "running" || status === "waiting";
}

function eventSequence(events: TaskEvent[]): number {
  return events.reduce((latest, event) => Math.max(latest, event.seq), 0);
}

export default function TasksPanel() {
  const [tasks, setTasks] = useState<BackgroundTask[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [events, setEvents] = useState<TaskEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [detailError, setDetailError] = useState("");
  const [actionError, setActionError] = useState("");
  const [steerMessage, setSteerMessage] = useState("");
  const [busy, setBusy] = useState<"steer" | "cancel" | null>(null);
  const lastEventSeq = useRef(0);

  const selectedTask = tasks.find((task) => task.id === selectedId) ?? null;

  const refresh = useCallback(async (active: () => boolean) => {
    if (!active()) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;

    try {
      const items = await api<BackgroundTask[]>("/api/tasks?limit=100");
      if (active()) {
        setTasks(items);
        setListError("");
      }
    } catch (error) {
      if (active()) setListError(errorMessage(error, "백그라운드 작업을 불러오지 못했습니다."));
    } finally {
      if (active()) setLoading(false);
    }

    if (!active()) return;
    if (!selectedId) return;
    try {
      const newEvents = await api<TaskEvent[]>(
        `/api/tasks/${encodeURIComponent(selectedId)}/events?after_seq=${lastEventSeq.current}`,
      );
      if (!active()) return;
      if (newEvents.length) {
        setEvents((current) => [...current, ...newEvents]);
        lastEventSeq.current = Math.max(lastEventSeq.current, eventSequence(newEvents));
      }
      setDetailError("");
    } catch (error) {
      if (active()) setDetailError(errorMessage(error, "이벤트 기록을 불러오지 못했습니다."));
    }
  }, [selectedId]);

  useEffect(() => {
    let mounted = true;
    const isMounted = () => mounted;
    void refresh(isMounted);

    const timer = typeof window !== "undefined"
      ? window.setInterval(() => { void refresh(isMounted); }, POLL_INTERVAL_MS)
      : null;
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") void refresh(isMounted);
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }

    return () => {
      mounted = false;
      if (timer !== null && typeof window !== "undefined") window.clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, [refresh]);

  const updateTask = useCallback((updated: BackgroundTask) => {
    setTasks((current) => {
      const exists = current.some((task) => task.id === updated.id);
      return exists
        ? current.map((task) => task.id === updated.id ? updated : task)
        : [updated, ...current];
    });
    if (updated.events) {
      setEvents(updated.events);
      lastEventSeq.current = eventSequence(updated.events);
    }
  }, []);

  function selectTask(taskId: string) {
    lastEventSeq.current = 0;
    setEvents([]);
    setDetailError("");
    setActionError("");
    setSteerMessage("");
    setSelectedId((current) => current === taskId ? null : taskId);
  }

  async function steer(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedTask || !isActive(selectedTask.status) || busy) return;
    const message = steerMessage.trim();
    if (!message) return;

    setBusy("steer");
    setActionError("");
    try {
      const updated = await api<BackgroundTask>(
        `/api/tasks/${encodeURIComponent(selectedTask.id)}/steer`,
        { method: "POST", body: JSON.stringify({ message }) },
      );
      updateTask(updated);
      setSteerMessage("");
    } catch (error) {
      setActionError(errorMessage(error, "추가 지시를 전달하지 못했습니다."));
    } finally {
      setBusy(null);
    }
  }

  async function cancel(task: BackgroundTask) {
    if (!isActive(task.status) || busy) return;
    if (typeof window !== "undefined" && !window.confirm(`“${task.title}” 작업을 취소할까요?`)) return;

    setBusy("cancel");
    setActionError("");
    try {
      const updated = await api<BackgroundTask>(
        `/api/tasks/${encodeURIComponent(task.id)}/cancel`,
        { method: "POST" },
      );
      updateTask(updated);
    } catch (error) {
      setActionError(errorMessage(error, "작업을 취소하지 못했습니다."));
    } finally {
      setBusy(null);
    }
  }

  return (
    <main className="tasks-panel" aria-labelledby="tasks-heading">
      <header className="tasks-panel-heading">
        <div>
          <p className="tasks-eyebrow">백그라운드 작업</p>
          <h1 id="tasks-heading">작업 진행 상황</h1>
          <p className="tasks-intro">오래 걸리는 작업의 상태와 진행 기록을 확인하고, 필요한 경우 추가 지시를 보낼 수 있어요.</p>
        </div>
        <span className="tasks-count" aria-label={`작업 ${tasks.length}개`}>{tasks.length}개</span>
      </header>

      {listError && <p className="tasks-error" role="alert">{listError}</p>}

      <div className="tasks-layout">
        <section className="tasks-list" aria-label="백그라운드 작업 목록" aria-busy={loading}>
          <div className="tasks-list-heading">
            <h2>내 작업</h2>
            {loading && <span className="tasks-loading" role="status">불러오는 중…</span>}
          </div>
          {!loading && !listError && tasks.length === 0 && (
            <div className="tasks-empty" role="status">
              <strong>아직 백그라운드 작업이 없어요.</strong>
              <p>작업이 시작되면 여기에서 진행 상황을 확인할 수 있습니다.</p>
            </div>
          )}
          <ul className="tasks-items">
            {tasks.map((task) => (
              <li key={task.id}>
                <button
                  type="button"
                  className={`task-row${selectedId === task.id ? " selected" : ""}`}
                  aria-pressed={selectedId === task.id}
                  onClick={() => selectTask(task.id)}
                >
                  <span className={`task-status status-${task.status}`}>
                    <i aria-hidden="true" />{STATUS_LABELS[task.status] ?? task.status}
                  </span>
                  <strong className="task-row-title">{task.title || "제목 없는 작업"}</strong>
                  <span className="task-row-prompt">{task.prompt}</span>
                  <time dateTime={task.updated_at}>{formatDate(task.updated_at)}</time>
                </button>
              </li>
            ))}
          </ul>
        </section>

        <section className="task-detail" aria-label="작업 상세">
          {!selectedTask ? (
            <div className="task-detail-empty">
              <span className="task-detail-mark" aria-hidden="true">↗</span>
              <h2>작업을 선택하세요</h2>
              <p>목록에서 작업을 선택하면 진행 기록과 조종 기능이 표시됩니다.</p>
            </div>
          ) : (
            <>
              <div className="task-detail-heading">
                <div>
                  <span className={`task-status status-${selectedTask.status}`}>
                    <i aria-hidden="true" />{STATUS_LABELS[selectedTask.status] ?? selectedTask.status}
                  </span>
                  <h2>{selectedTask.title || "제목 없는 작업"}</h2>
                </div>
                {isActive(selectedTask.status) && (
                  <button
                    type="button"
                    className="task-cancel-button"
                    onClick={() => { void cancel(selectedTask); }}
                    disabled={busy !== null}
                  >
                    {busy === "cancel" ? "취소 중…" : "작업 취소"}
                  </button>
                )}
              </div>

              <div className="task-prompt">
                <span>요청 내용</span>
                <p>{selectedTask.prompt}</p>
              </div>

              {selectedTask.status === "waiting" && selectedTask.waiting_reason === "approval_pending" && (
                <p className="task-approval-note" role="status">
                  승인이 필요한 단계입니다. 이 화면에서는 승인하지 않으며, 기존 승인 카드에서 내용을 확인해 주세요.
                </p>
              )}
              {selectedTask.result_text && (
                <div className="task-result">
                  <h3>작업 결과</h3>
                  <p>{selectedTask.result_text}</p>
                </div>
              )}
              {selectedTask.error && <p className="tasks-error" role="alert">{selectedTask.error}</p>}
              {detailError && <p className="tasks-error" role="alert">{detailError}</p>}
              {actionError && <p className="tasks-error" role="alert">{actionError}</p>}

              <div className="task-events-heading">
                <h3>진행 기록</h3>
                <span>{events.length}개</span>
              </div>
              {events.length === 0 ? (
                <p className="task-events-empty" role="status">아직 표시할 진행 기록이 없습니다.</p>
              ) : (
                <ol className="task-events">
                  {events.map((item) => (
                    <li key={item.seq}>
                      <span className="task-event-dot" aria-hidden="true" />
                      <div className="task-event-copy">
                        <strong>{EVENT_LABELS[item.kind] ?? item.kind}</strong>
                        {item.message && <p>{item.message}</p>}
                        <time dateTime={item.created_at}>{formatDate(item.created_at)}</time>
                      </div>
                    </li>
                  ))}
                </ol>
              )}

              {isActive(selectedTask.status) && (
                <form className="task-steer-form" onSubmit={(event) => { void steer(event); }}>
                  <label htmlFor="task-steer-message">추가 지시</label>
                  <textarea
                    id="task-steer-message"
                    value={steerMessage}
                    onChange={(event) => setSteerMessage(event.target.value)}
                    maxLength={2000}
                    rows={3}
                    placeholder="작업 중인 에이전트에게 전달할 내용을 입력하세요."
                    disabled={busy !== null}
                  />
                  <div className="task-steer-footer">
                    <span>{steerMessage.length}/2000자</span>
                    <button type="submit" className="task-steer-button" disabled={busy !== null || !steerMessage.trim()}>
                      {busy === "steer" ? "전달 중…" : "지시 전달"}
                    </button>
                  </div>
                </form>
              )}
            </>
          )}
        </section>
      </div>
    </main>
  );
}
