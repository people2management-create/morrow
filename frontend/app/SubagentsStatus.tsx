"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";

/** Read-only limits returned by ``GET /api/subagents/status`` (D5a backend). */
export type SubagentLimits = {
  max_concurrency?: number | null;
  max_per_turn?: number | null;
  max_steps?: number | null;
  max_tokens?: number | null;
  timeout_seconds?: number | null;
  effective_child_timeout_seconds?: number | null;
  turn_budget_seconds?: number | null;
  summary_max_chars?: number | null;
  max_depth?: number | null;
};

export type SubagentStatus = {
  enabled?: boolean | null;
  limits?: SubagentLimits | null;
};

export const SUBAGENTS_STATUS_PATH = "/api/subagents/status";

type StatusFetcher = <T>(path: string) => Promise<T>;

/**
 * The feature stays hidden unless the endpoint answers 200 with a status body.
 * 404 (``SUBAGENTS_ENABLED=0``), permission errors and network errors all hide it,
 * matching the ``featureTabs`` probe that only shows the tab on HTTP 200.
 */
export async function fetchSubagentStatus(fetcher: StatusFetcher = api): Promise<SubagentStatus | null> {
  try {
    const status = await fetcher<SubagentStatus>(SUBAGENTS_STATUS_PATH);
    return status && typeof status === "object" ? status : null;
  } catch {
    return null;
  }
}

function formatNumber(value: number | null | undefined): string {
  const number = typeof value === "number" && Number.isFinite(value) ? value : null;
  return number === null ? "—" : new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 1 }).format(number);
}

function formatSeconds(value: number | null | undefined): string {
  const number = typeof value === "number" && Number.isFinite(value) ? value : null;
  return number === null ? "—" : `${formatNumber(number)}초`;
}

type LimitRow = { key: string; label: string; detail: string; value: string };

export function limitRows(limits: SubagentLimits | null | undefined): LimitRow[] {
  return [
    { key: "max_concurrency", label: "동시 실행", detail: "한 번에 실행되는 자식 수", value: `${formatNumber(limits?.max_concurrency)}개` },
    { key: "max_per_turn", label: "턴당 호출", detail: "한 턴에서 위임할 수 있는 횟수", value: `${formatNumber(limits?.max_per_turn)}회` },
    { key: "max_steps", label: "자식 단계", detail: "자식이 도구를 쓰는 최대 단계", value: `${formatNumber(limits?.max_steps)}단계` },
    { key: "max_tokens", label: "자식 토큰", detail: "자식 한 번의 토큰 상한", value: `${formatNumber(limits?.max_tokens)}토큰` },
    { key: "effective_child_timeout_seconds", label: "자식 시간 상한", detail: "한 자식이 쓸 수 있는 시간(실효값)", value: formatSeconds(limits?.effective_child_timeout_seconds) },
    { key: "turn_budget_seconds", label: "턴 예산", detail: "한 턴 전체의 서브에이전트 시간", value: formatSeconds(limits?.turn_budget_seconds) },
    { key: "max_depth", label: "중첩 깊이", detail: "자식은 다시 위임할 수 없음", value: `${formatNumber(limits?.max_depth)}단계` },
    { key: "summary_max_chars", label: "요약 상한", detail: "부모에게 돌려주는 요약 글자 수", value: `${formatNumber(limits?.summary_max_chars)}자` },
  ];
}

/** Small status card. Renders nothing at all when the status is unknown or withheld. */
export function SubagentsStatusView({ status }: { status: SubagentStatus | null }) {
  if (!status) return null;
  const enabled = status.enabled !== false;
  const rows = limitRows(status.limits);

  return <main className="page-panel" aria-labelledby="subagents-title">
    <header className="page-heading">
      <div>
        <div className="eyebrow">SUBAGENTS</div>
        <h1 id="subagents-title">서브에이전트</h1>
        <p>필요할 때 자식 에이전트에게 일을 맡기고, 결과 요약만 돌려받습니다.</p>
      </div>
    </header>

    <section className="settings-section" aria-labelledby="subagents-status-title">
      <div className="section-title-row"><div><h2 id="subagents-status-title">상태</h2><span>서버 설정값</span></div></div>
      <div className="settings-card">
        <div className="integration-badge" aria-hidden="true">S</div>
        <div className="settings-card-copy">
          <strong>서브에이전트 {enabled ? "켜짐" : "꺼짐"}</strong>
          <span role="status">{enabled
            ? "이 서버에서 실제 서브에이전트가 켜져 있습니다. 자식은 부모가 허용한 도구만 쓸 수 있습니다."
            : "이 서버에서 서브에이전트가 꺼져 있습니다."}</span>
        </div>
        <span className="subtle-label">{enabled ? "활성" : "비활성"}</span>
      </div>
    </section>

    <div className="section-title-row"><div><h2>한도</h2><span>서버가 적용하는 값</span></div><span className="subtle-label">변경은 서버 설정에서</span></div>
    <div className="form-grid" aria-label="서브에이전트 한도">
      {rows.map(row => <div className="settings-card" key={row.key}>
        <div className="settings-card-copy"><strong>{row.label}</strong><span>{row.detail}</span></div>
        <strong>{row.value}</strong>
      </div>)}
    </div>

    <div className="info-banner"><span className="info-mark">i</span><p><strong>대화에서의 표시</strong> 자식의 도구 호출은 대화의 기존 도구 사용 기록(도구 호출·결과)에 그대로 나타납니다. 승인이 필요한 작업은 지금처럼 웹 앱에서 확인한 뒤 실행됩니다.</p></div>
  </main>;
}

/**
 * Mounted by the gated ``subagents`` feature tab. Stays hidden until the status
 * endpoint answers 200, so an off server never shows an empty screen.
 */
export default function SubagentsStatus() {
  const [status, setStatus] = useState<SubagentStatus | null>(null);

  useEffect(() => {
    let active = true;
    void fetchSubagentStatus().then(value => { if (active) setStatus(value); });
    return () => { active = false; };
  }, []);

  return <SubagentsStatusView status={status} />;
}
