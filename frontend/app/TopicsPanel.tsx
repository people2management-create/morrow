"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { api } from "../lib/api";

type TopicFact = {
  id: string;
  content: string;
  source?: string;
  created_at?: string;
  updated_at?: string;
};

type MemoryTopic = {
  id: string;
  name: string;
  summary?: string | null;
  status: "active" | "archived";
  fact_count?: number;
  updated_at?: string;
  facts?: TopicFact[];
};

type MemoryEpisode = {
  id: string;
  title: string;
  tldr?: string | null;
  body?: string | null;
  started_at: string;
  ended_at: string;
  topic_id?: string | null;
  topic_name?: string | null;
  message_count?: number;
  source?: string;
};

function localDateBound(value: string, endOfDay: boolean): string {
  const time = endOfDay ? "23:59:59" : "00:00:00";
  return new Date(`${value}T${time}`).toISOString();
}

export const topicsPanelApi = {
  listTopics(): Promise<MemoryTopic[]> {
    return api<MemoryTopic[]>("/api/memory/topics?include_archived=true&limit=100");
  },
  searchTopics(query: string): Promise<MemoryTopic[]> {
    const params = new URLSearchParams({ q: query.trim(), limit: "20" });
    return api<MemoryTopic[]>(`/api/memory/topics/search?${params.toString()}`);
  },
  getTopic(topicId: string): Promise<MemoryTopic> {
    return api<MemoryTopic>(`/api/memory/topics/${encodeURIComponent(topicId)}?fact_limit=100`);
  },
  updateTopic(topicId: string, changes: Pick<MemoryTopic, "name" | "summary" | "status">): Promise<MemoryTopic> {
    return api<MemoryTopic>(`/api/memory/topics/${encodeURIComponent(topicId)}`, {
      method: "PATCH",
      body: JSON.stringify(changes),
    });
  },
  deleteTopic(topicId: string): Promise<{ status: string }> {
    return api<{ status: string }>(`/api/memory/topics/${encodeURIComponent(topicId)}`, { method: "DELETE" });
  },
  deleteFact(topicId: string, factId: string): Promise<{ status: string }> {
    return api<{ status: string }>(
      `/api/memory/topics/${encodeURIComponent(topicId)}/facts/${encodeURIComponent(factId)}`,
      { method: "DELETE" },
    );
  },
  listEpisodes(startDate = "", endDate = ""): Promise<MemoryEpisode[]> {
    const params = new URLSearchParams({ limit: "50" });
    if (startDate) params.set("start_at", localDateBound(startDate, false));
    if (endDate) params.set("end_at", localDateBound(endDate, true));
    return api<MemoryEpisode[]>(`/api/memory/episodes?${params.toString()}`);
  },
  getEpisode(episodeId: string): Promise<MemoryEpisode> {
    return api<MemoryEpisode>(`/api/memory/episodes/${encodeURIComponent(episodeId)}`);
  },
  updateEpisode(episodeId: string, changes: Pick<MemoryEpisode, "title" | "tldr" | "body">): Promise<MemoryEpisode> {
    return api<MemoryEpisode>(`/api/memory/episodes/${encodeURIComponent(episodeId)}`, {
      method: "PATCH",
      body: JSON.stringify(changes),
    });
  },
  deleteEpisode(episodeId: string): Promise<{ status: string }> {
    return api<{ status: string }>(`/api/memory/episodes/${encodeURIComponent(episodeId)}`, { method: "DELETE" });
  },
};

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

function formatDate(value?: string | null): string {
  if (!value) return "시간 정보 없음";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("ko-KR", {
    year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(date);
}

export default function TopicsPanel() {
  const [activeSection, setActiveSection] = useState<"topics" | "episodes">("topics");
  const [topics, setTopics] = useState<MemoryTopic[]>([]);
  const [episodes, setEpisodes] = useState<MemoryEpisode[]>([]);
  const [selectedTopic, setSelectedTopic] = useState<MemoryTopic | null>(null);
  const [selectedEpisode, setSelectedEpisode] = useState<MemoryEpisode | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [topicQuery, setTopicQuery] = useState("");
  const [topicSearchActive, setTopicSearchActive] = useState(false);
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [editingTopic, setEditingTopic] = useState(false);
  const [topicName, setTopicName] = useState("");
  const [topicSummary, setTopicSummary] = useState("");
  const [topicStatus, setTopicStatus] = useState<"active" | "archived">("active");
  const [editingEpisode, setEditingEpisode] = useState(false);
  const [episodeTitle, setEpisodeTitle] = useState("");
  const [episodeSummary, setEpisodeSummary] = useState("");
  const [episodeBody, setEpisodeBody] = useState("");

  const loadInitial = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [topicRows, episodeRows] = await Promise.all([
        topicsPanelApi.listTopics(),
        topicsPanelApi.listEpisodes(),
      ]);
      setTopics(topicRows);
      setEpisodes(episodeRows);
    } catch (err) {
      setError(errorText(err, "주제와 에피소드를 불러오지 못했습니다."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void loadInitial(); }, [loadInitial]);

  async function searchTopics(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    setNotice("");
    setSelectedTopic(null);
    setDetailLoading(false);
    setBusy(true);
    try {
      const query = topicQuery.trim();
      setTopics(query ? await topicsPanelApi.searchTopics(query) : await topicsPanelApi.listTopics());
      setTopicSearchActive(Boolean(query));
    } catch (err) {
      setError(errorText(err, "주제를 검색하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function clearTopicSearch() {
    setTopicQuery("");
    setTopicSearchActive(false);
    setSelectedTopic(null);
    setError("");
    setNotice("");
    setBusy(true);
    try {
      setTopics(await topicsPanelApi.listTopics());
    } catch (err) {
      setError(errorText(err, "주제 목록을 불러오지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function openTopic(topicId: string) {
    setError("");
    setNotice("");
    setDetailLoading(true);
    try {
      setSelectedTopic(await topicsPanelApi.getTopic(topicId));
      setEditingTopic(false);
    } catch (err) {
      setError(errorText(err, "주제 내용을 불러오지 못했습니다."));
    } finally {
      setDetailLoading(false);
    }
  }

  function beginTopicEdit(topic: MemoryTopic) {
    setTopicName(topic.name);
    setTopicSummary(topic.summary || "");
    setTopicStatus(topic.status);
    setEditingTopic(true);
  }

  async function saveTopic(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedTopic || !topicName.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated = await topicsPanelApi.updateTopic(selectedTopic.id, {
        name: topicName.trim(), summary: topicSummary, status: topicStatus,
      });
      setSelectedTopic(updated);
      setTopics(current => current.map(item => item.id === updated.id ? { ...item, ...updated } : item));
      setEditingTopic(false);
      setNotice("주제 정보를 저장했습니다.");
    } catch (err) {
      setError(errorText(err, "주제 정보를 저장하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function removeTopic() {
    if (!selectedTopic) return;
    const confirmed = window.confirm(`“${selectedTopic.name}” 주제와 여기에 연결된 사실을 삭제할까요?\n\n삭제 후 복구할 수 없습니다.`);
    if (!confirmed) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await topicsPanelApi.deleteTopic(selectedTopic.id);
      setTopics(current => current.filter(item => item.id !== selectedTopic.id));
      setSelectedTopic(null);
      setEditingTopic(false);
      setNotice("주제를 삭제했습니다.");
    } catch (err) {
      setError(errorText(err, "주제를 삭제하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function removeFact(fact: TopicFact) {
    if (!selectedTopic) return;
    const confirmed = window.confirm(`이 사실을 삭제할까요?\n\n${fact.content}\n\n삭제 후 복구할 수 없습니다.`);
    if (!confirmed) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated = await topicsPanelApi.deleteFact(selectedTopic.id, fact.id);
      const refreshed = await topicsPanelApi.getTopic(selectedTopic.id);
      setSelectedTopic(refreshed);
      setTopics(current => current.map(item => item.id === refreshed.id ? { ...item, ...refreshed } : item));
      setNotice(updated.status === "deleted" ? "사실을 삭제했습니다." : "변경 사항을 반영했습니다.");
    } catch (err) {
      setError(errorText(err, "사실을 삭제하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function applyEpisodeFilter(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (startDate && endDate && startDate > endDate) {
      setError("종료일은 시작일보다 빠를 수 없습니다.");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    setSelectedEpisode(null);
    try {
      setEpisodes(await topicsPanelApi.listEpisodes(startDate, endDate));
    } catch (err) {
      setError(errorText(err, "에피소드 목록을 불러오지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function openEpisode(episodeId: string) {
    setError("");
    setNotice("");
    setDetailLoading(true);
    try {
      setSelectedEpisode(await topicsPanelApi.getEpisode(episodeId));
      setEditingEpisode(false);
    } catch (err) {
      setError(errorText(err, "에피소드 내용을 불러오지 못했습니다."));
    } finally {
      setDetailLoading(false);
    }
  }

  function beginEpisodeEdit(episode: MemoryEpisode) {
    setEpisodeTitle(episode.title);
    setEpisodeSummary(episode.tldr || "");
    setEpisodeBody(episode.body || "");
    setEditingEpisode(true);
  }

  async function saveEpisode(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedEpisode || !episodeTitle.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated = await topicsPanelApi.updateEpisode(selectedEpisode.id, {
        title: episodeTitle.trim(), tldr: episodeSummary, body: episodeBody,
      });
      setSelectedEpisode(updated);
      setEpisodes(current => current.map(item => item.id === updated.id ? { ...item, ...updated } : item));
      setEditingEpisode(false);
      setNotice("에피소드 내용을 저장했습니다.");
    } catch (err) {
      setError(errorText(err, "에피소드 내용을 저장하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function removeEpisode() {
    if (!selectedEpisode) return;
    const confirmed = window.confirm(`“${selectedEpisode.title}” 에피소드를 삭제할까요?\n\n삭제 후 복구할 수 없습니다.`);
    if (!confirmed) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await topicsPanelApi.deleteEpisode(selectedEpisode.id);
      setEpisodes(current => current.filter(item => item.id !== selectedEpisode.id));
      setSelectedEpisode(null);
      setEditingEpisode(false);
      setNotice("에피소드를 삭제했습니다.");
    } catch (err) {
      setError(errorText(err, "에피소드를 삭제하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  return <section className="page-panel topics-panel" aria-labelledby="topics-panel-title">
    <div className="page-heading topics-heading">
      <div>
        <div className="eyebrow">MEMORY ARCHIVE</div>
        <h1 id="topics-panel-title">주제별 기억</h1>
        <p>주제와 대화 에피소드를 살펴보고 정리합니다. 기존 「기억」 탭의 개별 기억과는 별도의 기록입니다.</p>
      </div>
      <span className="page-icon memory-icon topics-heading-icon" aria-hidden="true"><span>기</span></span>
    </div>

    <div className="topics-note"><span className="info-mark" aria-hidden="true">i</span><p>새 주제와 에피소드는 승인된 기억 저장 흐름에서만 만들어집니다. 이 화면에서는 조회·검색·수정·삭제만 할 수 있습니다.</p></div>

    {error && <div className="topics-error" role="alert"><span>{error}</span><button type="button" className="topics-text-button" onClick={() => void loadInitial()}>다시 불러오기</button></div>}
    {notice && <p className="topics-notice" role="status">{notice}</p>}

    <div className="topics-switch" role="tablist" aria-label="기억 종류">
      <button type="button" role="tab" aria-selected={activeSection === "topics"} className={activeSection === "topics" ? "active" : ""} onClick={() => setActiveSection("topics")}>주제</button>
      <button type="button" role="tab" aria-selected={activeSection === "episodes"} className={activeSection === "episodes" ? "active" : ""} onClick={() => setActiveSection("episodes")}>에피소드</button>
    </div>

    {loading ? <div className="topics-loading" role="status" aria-live="polite">주제별 기억을 불러오는 중…</div> : activeSection === "topics" ? <div className="topics-workspace">
      <aside className="topics-sidebar" aria-label="주제 목록">
        <div className="topics-section-heading"><div><h2>주제 목록</h2><span>{topics.length}개</span></div></div>
        <form className="topics-search" onSubmit={searchTopics} role="search">
          <label htmlFor="topics-search-input">주제 검색</label>
          <div className="topics-search-row"><input id="topics-search-input" value={topicQuery} onChange={event => setTopicQuery(event.target.value)} placeholder="이름이나 요약 검색" maxLength={200} /><button type="submit" disabled={busy}>{busy ? "검색 중…" : "검색"}</button></div>
          {topicSearchActive && <button type="button" className="topics-text-button" onClick={() => void clearTopicSearch()}>검색 지우기</button>}
        </form>
        {topics.length === 0 ? <div className="topics-empty compact"><strong>{topicSearchActive ? "검색 결과가 없습니다." : "아직 저장된 주제가 없습니다."}</strong><span>{topicSearchActive ? "다른 검색어로 다시 찾아보세요." : "승인된 기억 저장으로 주제가 쌓이면 여기에 표시됩니다."}</span></div> : <ul className="topics-list">
          {topics.map(topic => <li key={topic.id}><button type="button" className={`topics-list-item ${selectedTopic?.id === topic.id ? "selected" : ""}`} onClick={() => void openTopic(topic.id)} aria-current={selectedTopic?.id === topic.id ? "true" : undefined}>
            <span className="topics-list-copy"><strong>{topic.name}</strong><span>{topic.summary?.trim() || "요약이 아직 없습니다."}</span></span><span className="topics-list-meta"><small>{topic.fact_count ?? 0}개 사실</small>{topic.status === "archived" && <small className="topics-archived">보관됨</small>}</span>
          </button></li>)}
        </ul>}
      </aside>

      <div className="topics-detail" aria-live="polite">
        {detailLoading && <div className="topics-loading">주제 내용을 불러오는 중…</div>}
        {!detailLoading && !selectedTopic && <div className="topics-empty"><strong>주제를 선택하세요</strong><span>목록에서 주제를 선택하면 요약과 저장된 사실을 볼 수 있습니다.</span></div>}
        {!detailLoading && selectedTopic && <>
          <div className="topics-detail-heading"><div><span className={`topics-status ${selectedTopic.status}`}>{selectedTopic.status === "active" ? "활성" : "보관됨"}</span><h2>{selectedTopic.name}</h2><p>{selectedTopic.fact_count ?? selectedTopic.facts?.length ?? 0}개 사실 · 최근 변경 {formatDate(selectedTopic.updated_at)}</p></div>
            <div className="topics-actions"><button type="button" className="topics-secondary-button" onClick={() => editingTopic ? setEditingTopic(false) : beginTopicEdit(selectedTopic)} disabled={busy}>{editingTopic ? "취소" : "수정"}</button><button type="button" className="topics-danger-button" onClick={() => void removeTopic()} disabled={busy}>주제 삭제</button></div>
          </div>
          {editingTopic ? <form className="topics-edit-form" onSubmit={saveTopic}>
            <label htmlFor="topics-topic-name">주제 이름</label><input id="topics-topic-name" value={topicName} onChange={event => setTopicName(event.target.value)} maxLength={60} required />
            <label htmlFor="topics-topic-summary">요약</label><textarea id="topics-topic-summary" value={topicSummary} onChange={event => setTopicSummary(event.target.value)} maxLength={4000} rows={4} />
            <label htmlFor="topics-topic-status">상태</label><select id="topics-topic-status" value={topicStatus} onChange={event => setTopicStatus(event.target.value as "active" | "archived")}><option value="active">활성</option><option value="archived">보관</option></select>
            <div className="topics-form-actions"><button type="button" className="topics-secondary-button" onClick={() => setEditingTopic(false)} disabled={busy}>취소</button><button type="submit" className="topics-primary-button" disabled={busy || !topicName.trim()}>{busy ? "저장 중…" : "변경 저장"}</button></div>
          </form> : <>
            <div className="topics-summary"><h3>요약</h3><p>{selectedTopic.summary?.trim() || "등록된 요약이 없습니다."}</p></div>
            <div className="topics-section-heading"><div><h3>저장된 사실</h3><span>{selectedTopic.facts?.length ?? 0}개</span></div></div>
            {!selectedTopic.facts?.length ? <div className="topics-empty compact"><strong>이 주제에 연결된 사실이 없습니다.</strong><span>새 사실은 승인된 저장 흐름을 통해 추가됩니다.</span></div> : <ul className="topics-facts">
              {selectedTopic.facts.map(fact => <li key={fact.id}><div><p>{fact.content}</p>{fact.source && <small>출처: {fact.source}</small>}</div><button type="button" className="topics-text-button danger" onClick={() => void removeFact(fact)} disabled={busy}>삭제</button></li>)}
            </ul>}
          </>}
        </>}
      </div>
    </div> : <div className="topics-episodes-view">
      <form className="topics-date-filter" onSubmit={applyEpisodeFilter}>
        <div><label htmlFor="topics-start-date">시작일</label><input id="topics-start-date" type="date" value={startDate} onChange={event => setStartDate(event.target.value)} /></div>
        <span aria-hidden="true">—</span>
        <div><label htmlFor="topics-end-date">종료일</label><input id="topics-end-date" type="date" value={endDate} onChange={event => setEndDate(event.target.value)} /></div>
        <button type="submit" className="topics-primary-button" disabled={busy}>{busy ? "불러오는 중…" : "기간 적용"}</button>
        {(startDate || endDate) && <button type="button" className="topics-text-button" onClick={() => { setStartDate(""); setEndDate(""); setSelectedEpisode(null); setError(""); setBusy(true); void topicsPanelApi.listEpisodes().then(setEpisodes).catch(err => setError(errorText(err, "에피소드 목록을 불러오지 못했습니다."))).finally(() => setBusy(false)); }}>초기화</button>}
      </form>
      <div className="topics-episodes-layout">
        <div className="topics-episode-list" aria-label="에피소드 목록">
          <div className="topics-section-heading"><div><h2>에피소드</h2><span>{episodes.length}개</span></div></div>
          {episodes.length === 0 ? <div className="topics-empty"><strong>표시할 에피소드가 없습니다.</strong><span>{startDate || endDate ? "선택한 기간을 넓혀 보세요." : "승인된 기억 저장에서 기록된 대화가 여기에 표시됩니다."}</span></div> : <ul className="topics-list">
            {episodes.map(episode => <li key={episode.id}><button type="button" className={`topics-list-item ${selectedEpisode?.id === episode.id ? "selected" : ""}`} onClick={() => void openEpisode(episode.id)} aria-current={selectedEpisode?.id === episode.id ? "true" : undefined}>
              <span className="topics-list-copy"><strong>{episode.title}</strong><span>{episode.tldr?.trim() || episode.body?.trim() || "요약이 없습니다."}</span></span><span className="topics-list-meta"><small>{formatDate(episode.ended_at)}</small></span>
            </button></li>)}
          </ul>}
        </div>
        <div className="topics-detail topics-episode-detail" aria-live="polite">
          {detailLoading && <div className="topics-loading">에피소드 내용을 불러오는 중…</div>}
          {!detailLoading && !selectedEpisode && <div className="topics-empty"><strong>에피소드를 선택하세요</strong><span>목록에서 대화를 선택하면 저장된 내용을 확인하고 정리할 수 있습니다.</span></div>}
          {!detailLoading && selectedEpisode && <>
            <div className="topics-detail-heading"><div><span className="topics-status active">에피소드</span><h2>{selectedEpisode.title}</h2><p>{formatDate(selectedEpisode.started_at)} – {formatDate(selectedEpisode.ended_at)}{selectedEpisode.topic_name ? ` · ${selectedEpisode.topic_name}` : ""}</p></div>
              <div className="topics-actions"><button type="button" className="topics-secondary-button" onClick={() => editingEpisode ? setEditingEpisode(false) : beginEpisodeEdit(selectedEpisode)} disabled={busy}>{editingEpisode ? "취소" : "수정"}</button><button type="button" className="topics-danger-button" onClick={() => void removeEpisode()} disabled={busy}>삭제</button></div>
            </div>
            {editingEpisode ? <form className="topics-edit-form" onSubmit={saveEpisode}>
              <label htmlFor="topics-episode-title">제목</label><input id="topics-episode-title" value={episodeTitle} onChange={event => setEpisodeTitle(event.target.value)} maxLength={160} required />
              <label htmlFor="topics-episode-summary">요약</label><textarea id="topics-episode-summary" value={episodeSummary} onChange={event => setEpisodeSummary(event.target.value)} maxLength={2000} rows={3} />
              <label htmlFor="topics-episode-body">내용</label><textarea id="topics-episode-body" value={episodeBody} onChange={event => setEpisodeBody(event.target.value)} maxLength={100000} rows={8} />
              <div className="topics-form-actions"><button type="button" className="topics-secondary-button" onClick={() => setEditingEpisode(false)} disabled={busy}>취소</button><button type="submit" className="topics-primary-button" disabled={busy || !episodeTitle.trim()}>{busy ? "저장 중…" : "변경 저장"}</button></div>
            </form> : <div className="topics-episode-copy"><h3>요약</h3><p>{selectedEpisode.tldr?.trim() || "등록된 요약이 없습니다."}</p><h3>대화 내용</h3><p className="topics-episode-body">{selectedEpisode.body?.trim() || "저장된 본문이 없습니다."}</p><small>{selectedEpisode.message_count ?? 0}개 메시지 · {selectedEpisode.source || "출처 정보 없음"}</small></div>}
          </>}
        </div>
      </div>
    </div>}
  </section>;
}
