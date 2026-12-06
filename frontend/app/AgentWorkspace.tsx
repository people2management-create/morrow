"use client";

import { FormEvent } from "react";
import { OrchestratorAgentId, OrchestratorRun, formatDate } from "@/lib/api";

type Props = {
  prompt: string;
  targets: OrchestratorAgentId[];
  busy: boolean;
  result: OrchestratorRun | null;
  onPromptChange: (value: string) => void;
  onToggleTarget: (agentId: OrchestratorAgentId) => void;
  onRun: (event: FormEvent) => void;
};

const agentOptions: { id: OrchestratorAgentId; name: string; description: string; icon: string }[] = [
  { id: "calendar", name: "캘린더 담당", description: "일정 초안과 필요한 정보 점검", icon: "◷" },
  { id: "code", name: "코딩 담당", description: "요구사항과 검증 기준 정리", icon: "⌘" },
  { id: "image", name: "이미지 담당", description: "장면·스타일 프롬프트 준비", icon: "▧" },
];

export default function AgentWorkspace({ prompt, targets, busy, result, onPromptChange, onToggleTarget, onRun }: Props) {
  return <section className="page-panel">
    <div className="page-heading"><div><div className="eyebrow">TEAM ORCHESTRATION</div><h1>에이전트 오케스트레이터</h1><p>하나의 요청을 캘린더·코딩·이미지 담당 에이전트에게 나눠 맡기고 결과를 한곳에서 확인합니다.</p></div><span className="page-icon agent-icon">◎</span></div>

    <div className="info-banner orchestrator-safety"><span className="info-mark">i</span><p><strong>시연용 · 현재는 로컬 모의 실행</strong> Google 계정 연결이나 외부 캘린더·유료 이미지 API 호출 없이 작업 분배만 시연합니다. 일정 생성, 코드 실행, 이미지 생성은 일어나지 않습니다.</p></div>

    <div className="agent-roster">
      {agentOptions.map(agent => <article className={`agent-roster-card ${agent.id}`} key={agent.id}>
        <span className="agent-roster-icon">{agent.icon}</span><div><strong>{agent.name}</strong><span>{agent.description}</span></div>
      </article>)}
    </div>

    <form className="orchestrator-form" onSubmit={onRun}>
      <label className="field-label" htmlFor="orchestrator-prompt">맡길 작업<textarea id="orchestrator-prompt" value={prompt} onChange={event => onPromptChange(event.target.value)} placeholder="예: 다음 주 제품 런칭 준비를 위해 회의 일정 초안을 잡고, 예약 API 코드 요구사항과 프로모션 이미지 콘셉트를 각각 정리해줘." rows={4} maxLength={8000} /></label>
      <fieldset className="agent-picker">
        <legend>담당 에이전트</legend>
        {agentOptions.map(agent => <label className={`agent-option ${targets.includes(agent.id) ? "selected" : ""}`} key={agent.id}>
          <input type="checkbox" checked={targets.includes(agent.id)} onChange={() => onToggleTarget(agent.id)} />
          <span className={`agent-option-icon ${agent.id}`}>{agent.icon}</span>
          <span className="agent-option-copy"><strong>{agent.name}</strong><small>{agent.description}</small></span>
        </label>)}
      </fieldset>
      <div className="form-footer"><span>에이전트는 병렬로 실행되며, 이번 결과는 외부 변경 없는 모의 응답입니다.</span><button className="primary-btn" disabled={!prompt.trim() || !targets.length || busy}>{busy ? "담당자에게 위임 중…" : "작업 위임하기"}<span className="button-arrow">→</span></button></div>
    </form>

    {!targets.length && <div className="agent-selection-hint" role="status">실행할 담당 에이전트를 하나 이상 선택하세요.</div>}

    {result && <section className="orchestrator-results" aria-live="polite">
      <div className="section-title-row"><div><h2>위임 결과</h2><span>{result.agents.length}개 에이전트 · {formatDate(result.created_at, { hour: "2-digit", minute: "2-digit" })}</span></div><span className="mock-run-pill">시연용 · MOCK RUN</span></div>
      <div className="orchestration-summary"><span className="orchestration-summary-icon">✓</span><p>{result.summary}</p></div>
      {result.agents.length > 0 ? <div className="agent-result-grid">
        {result.agents.map(agent => {
          const option = agentOptions.find(item => item.id === agent.id);
          return <article className={`agent-result-card ${agent.id}`} key={agent.id}>
            <div className="agent-result-heading"><span className={`agent-result-icon ${agent.id}`}>{option?.icon}</span><div><strong>{agent.name}</strong><span>모의 작업 완료</span></div><span className="agent-complete-dot" /></div>
            <p className="agent-result-summary">{agent.summary}</p>
            {agent.prompt_preview && <div className="agent-prompt-preview"><span>프롬프트 미리보기</span><p>{agent.prompt_preview}</p></div>}
            <div className="agent-result-note">{agent.preview}</div>
          </article>;
        })}
      </div> : <div className="empty-state compact"><strong>위임할 작업을 찾지 못했습니다</strong><span>요청을 적고 캘린더·코딩·이미지 담당자를 선택해 주세요.</span></div>}
    </section>}
  </section>;
}
