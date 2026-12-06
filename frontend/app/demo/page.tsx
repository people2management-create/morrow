"use client";

import { FormEvent, useState } from "react";
import { ArrowUp, Brain, CalendarDays, MessageSquareText, Plus, Sparkles, type LucideIcon } from "lucide-react";

type PreviewTab = "대화" | "에이전트" | "일정" | "기억";
type PreviewMessage = { role: "user" | "assistant"; text: string };

const tabs: { label: PreviewTab; icon: string }[] = [
  { label: "대화", icon: "chat" },
  { label: "에이전트", icon: "agents" },
  { label: "일정", icon: "calendar" },
  { label: "기억", icon: "memory" },
];

const suggestions = [
  { icon: "✦", title: "오늘 할 일 정리", prompt: "오늘 해야 할 일을 우선순위로 정리해줘." },
  { icon: "▤", title: "문서 요약", prompt: "회의 노트를 핵심 결정과 다음 할 일로 정리해줘." },
  { icon: "◷", title: "일정 계획 세우기", prompt: "이번 주 일정을 보고 집중할 시간을 계획해줘." },
];

function Icon({ name }: { name: string }) {
  const icons: Record<string, LucideIcon> = { chat: MessageSquareText, agents: Sparkles, calendar: CalendarDays, memory: Brain, send: ArrowUp, plus: Plus };
  const IconComponent = icons[name] || MessageSquareText;
  return <IconComponent className="icon" aria-hidden="true" strokeWidth={1.7} />;
}

function BrandMark() {
  return <span className="brand-mark" aria-hidden="true"><span /><span /><span /><span /></span>;
}

function replyFor(prompt: string) {
  if (prompt.includes("일정") || prompt.includes("주")) {
    return "좋아요. 먼저 이번 주의 고정 일정을 확인하고, 비어 있는 시간에 집중할 일을 배치해볼게요. 실제 캘린더 변경은 제안 내용을 확인하고 승인한 뒤에만 진행됩니다.";
  }
  if (prompt.includes("문서") || prompt.includes("회의")) {
    return "회의 노트를 붙여 넣거나 파일로 첨부하면 핵심 결정, 담당자, 다음 할 일로 나눠 정리할 수 있어요. 이 미리보기에서는 첨부 파일을 처리하거나 저장하지 않습니다.";
  }
  return "좋아요. 우선순위와 예상 시간을 함께 정리해볼게요. 실제 작업이나 외부 일정 변경은 초안을 확인하고 승인한 뒤에만 진행됩니다.";
}

export default function DemoPage() {
  const [activeTab, setActiveTab] = useState<PreviewTab>("대화");
  const [draft, setDraft] = useState("");
  const [messages, setMessages] = useState<PreviewMessage[]>([]);

  function send(event: FormEvent) {
    event.preventDefault();
    const prompt = draft.trim();
    if (!prompt) return;
    setMessages(current => [...current, { role: "user", text: prompt }, { role: "assistant", text: replyFor(prompt) }]);
    setDraft("");
  }

  function resetChat() {
    setActiveTab("대화");
    setDraft("");
    setMessages([]);
  }

  return <main className="app-shell preview-shell">
    <aside className="sidebar preview-sidebar">
      <div className="side-brand"><BrandMark /><span>morrow</span><span className="beta-pill">PREVIEW</span></div>
      <div className="preview-sidebar-intro"><span className="eyebrow">YOUR PERSONAL SPACE</span><p>생각을 놓고, 함께 정리하는 곳</p></div>
      <button className="new-chat" onClick={resetChat}><Icon name="plus" /><span>새 대화</span></button>
      <div className="nav-caption">WORKSPACE</div>
      <nav className="primary-nav" aria-label="미리보기 메뉴">
        {tabs.map(tab => <button key={tab.label} className={`nav-item ${activeTab === tab.label ? "active" : ""}`} onClick={() => setActiveTab(tab.label)}><Icon name={tab.icon} /><span>{tab.label}</span></button>)}
      </nav>
      <div className="nav-caption preview-history-label">최근 대화</div>
      <div className="preview-history"><button className="preview-history-item selected" onClick={resetChat}>오늘을 차분히 시작하기</button><button className="preview-history-item" onClick={() => { setActiveTab("일정"); }}>이번 주 일정 정리</button></div>
      <div className="sidebar-spacer" />
      <div className="preview-safety"><span className="preview-safety-dot" /><span>미리보기 · 입력은 저장되지 않아요</span></div>
      <a className="preview-signup-link" href="/">계정 만들기 <span>→</span></a>
    </aside>

    <section className="main-area preview-main-area">
      <header className="topbar preview-topbar">
        <div className="breadcrumb"><span>개인 공간</span><span className="crumb-sep">/</span><strong>{activeTab}</strong></div>
        <div className="preview-mobile-brand"><BrandMark /><strong>morrow</strong></div>
        <div className="topbar-right"><span className="system-status"><i />인터랙티브 미리보기</span><span className="top-avatar preview-avatar">J</span></div>
      </header>

      <div className="content-area preview-content-area">
        {activeTab === "대화" && <section className="demo-chat-workspace">
          <div className="demo-home-content">
            <div className="demo-date-row"><span>개인 작업 공간</span><span className="demo-soft-badge"><i /> 오늘도 함께할게요</span></div>
            <div className="demo-welcome">
              <div className="demo-assistant-orb"><BrandMark /><span>✦</span></div>
              <div><div className="eyebrow">YOUR DAY, IN ONE PLACE</div><h1>무엇부터 도와드릴까요?</h1><p>하고 싶은 일을 편하게 적어주세요.<br className="desktop-break" /> 계획을 함께 만들고, 실행 전에는 꼭 확인받아요.</p></div>
            </div>
            {messages.length === 0 ? <div className="demo-suggestion-grid">{suggestions.map(item => <button key={item.title} className="demo-suggestion" onClick={() => setDraft(item.prompt)}><span className="demo-suggestion-icon">{item.icon}</span><span className="demo-suggestion-copy"><strong>{item.title}</strong><small>{item.prompt}</small></span><span className="demo-suggestion-arrow">↗</span></button>)}</div> : <div className="demo-message-list" aria-live="polite">{messages.map((message, index) => <article className={`demo-message ${message.role}`} key={`${index}-${message.role}`}><div className={`demo-message-avatar ${message.role}`}>{message.role === "assistant" ? <BrandMark /> : "J"}</div><div className="demo-message-copy"><strong>{message.role === "assistant" ? "morrow" : "나"}</strong><p>{message.text}</p>{message.role === "assistant" && <span className="demo-approval-note"><i /> 외부 작업은 승인 후 진행</span>}</div></article>)}</div>}
          </div>
          <div className="demo-composer-wrap">
            <div className="demo-composer-hint"><span /> 외부 작업은 초안을 확인하고 승인한 뒤에만 실행돼요.</div>
            <form className="demo-composer" onSubmit={send}><textarea value={draft} onChange={event => setDraft(event.target.value)} onKeyDown={event => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); send(event); } }} placeholder="무엇이든 편하게 물어보세요…" rows={2} aria-label="미리보기 메시지 입력" /><div className="demo-composer-footer"><span>미리보기 응답은 저장되지 않습니다</span><button type="submit" className="demo-send-button" disabled={!draft.trim()} aria-label="보내기"><Icon name="send" /></button></div></form>
          </div>
        </section>}

        {activeTab === "에이전트" && <section className="demo-feature-page"><span className="eyebrow">YOUR HELPERS</span><h1>필요한 일에 맞춰 함께 움직여요</h1><p className="demo-feature-lead">한 번에 맡기거나, 원하는 역할만 골라 요청할 수 있어요.</p><div className="demo-feature-grid"><article><span className="demo-feature-icon lilac">◷</span><strong>일정 담당</strong><p>할 일을 시간에 맞춰 정리하고 준비물을 확인해요.</p></article><article><span className="demo-feature-icon blue">⌘</span><strong>코딩 담당</strong><p>요구사항을 정리하고 검토할 수 있는 코드 초안을 만들어요.</p></article><article><span className="demo-feature-icon peach">✦</span><strong>아이디어 담당</strong><p>흩어진 생각을 요약하고 다음 단계로 이어줘요.</p></article></div><div className="demo-review-banner"><span>✓</span><p><strong>마지막 결정은 항상 사용자에게</strong><br />외부로 전송되거나 되돌리기 어려운 작업은 확인을 거쳐 진행합니다.</p></div></section>}

        {activeTab === "일정" && <section className="demo-feature-page"><span className="eyebrow">A GENTLER PLAN</span><h1>하루의 흐름을 한눈에</h1><p className="demo-feature-lead">일정은 보기 쉽게, 바뀌면 다시 조정할 수 있게.</p><div className="demo-day-card"><div className="demo-day-heading"><div><span>오늘</span><strong>목요일, 6월 12일</strong></div><span className="demo-day-weather">☀︎ 22°</span></div><div className="demo-timeline"><div><time>09:30</time><span className="demo-timeline-dot violet" /><p><strong>이번 주 계획 훑어보기</strong><small>15분 · 여유 있게 시작</small></p></div><div><time>11:00</time><span className="demo-timeline-dot green" /><p><strong>집중 작업 시간</strong><small>프로젝트 초안 · 1시간</small></p></div><div><time>14:30</time><span className="demo-timeline-dot amber" /><p><strong>팀 체크인</strong><small>회의 메모를 준비해 두었어요</small></p></div></div></div><div className="demo-review-banner"><span>i</span><p>이 일정은 화면 예시입니다. 실제 캘린더와 연결되어 있지 않아요.</p></div></section>}

        {activeTab === "기억" && <section className="demo-feature-page"><span className="eyebrow">YOUR CONTEXT, YOUR CHOICE</span><h1>나에 대해 기억할 내용을 직접 관리해요</h1><p className="demo-feature-lead">원하는 응답 방식과 반복해서 참고할 정보를 한곳에.</p><div className="demo-memory-card"><div className="demo-memory-icon">✳</div><div><strong>답변은 한국어로, 핵심부터</strong><p>응답 방식 · 내가 직접 저장함</p></div><span className="demo-memory-toggle">켜짐</span></div><div className="demo-memory-card"><div className="demo-memory-icon mint">◷</div><div><strong>오전에는 집중 시간을 선호</strong><p>일정 선호 · 내가 직접 저장함</p></div><span className="demo-memory-toggle">켜짐</span></div><div className="demo-review-banner"><span>✓</span><p>기억은 확인하고 수정하거나 언제든 지울 수 있도록 설계합니다.</p></div></section>}
      </div>

      <nav className="mobile-tab-bar preview-tab-bar" aria-label="미리보기 메뉴">{tabs.map(tab => <button type="button" key={tab.label} className={`mobile-tab ${activeTab === tab.label ? "active" : ""}`} onClick={() => setActiveTab(tab.label)}><Icon name={tab.icon} /><span>{tab.label}</span></button>)}</nav>
    </section>
  </main>;
}
