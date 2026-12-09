import { useEffect, useState } from "react";
import { api, type AdminMetrics } from "@/lib/api";

type MetricsRange = "7d" | "30d";
type ModelMetrics = {
  calls?: number | null;
  latency?: { p50_ms?: number | null; p95_ms?: number | null } | null;
  token_usage?: {
    calls_with_usage?: number | null;
    prompt_tokens_total?: number | null;
    completion_tokens_total?: number | null;
  } | null;
  successes?: number | null;
  success_rate?: number | null;
};
type ToolMetrics = {
  calls?: number | null;
  successes?: number | null;
  success_rate?: number | null;
  statuses?: Record<string, number> | null;
};
type MetricsResponse = AdminMetrics & {
  models?: Record<string, ModelMetrics> | null;
  tools?: Record<string, ToolMetrics> | null;
};

export function metricsEndpoint(range: MetricsRange): string {
  return `/api/admin/metrics?range=${range}`;
}

export function fetchMetrics(range: MetricsRange): Promise<MetricsResponse> {
  return api<MetricsResponse>(metricsEndpoint(range));
}

function finiteNumber(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function formatCount(value: number | null | undefined): string {
  const number = finiteNumber(value);
  return number === null ? "—" : new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 0 }).format(number);
}

function formatLatency(value: number | null | undefined): string {
  const number = finiteNumber(value);
  return number === null ? "—" : `${formatCount(number)} ms`;
}

function formatRate(value: number | null | undefined): string {
  const number = finiteNumber(value);
  if (number === null || number < 0 || number > 1) return "—";
  return new Intl.NumberFormat("ko-KR", { style: "percent", maximumFractionDigits: 1 }).format(number);
}

function formatStatuses(statuses: Record<string, number> | null | undefined): string {
  const entries = Object.entries(statuses ?? {}).sort(([a], [b]) => a.localeCompare(b));
  return entries.length ? entries.map(([status, count]) => `${status} ${formatCount(count)}`).join(" · ") : "—";
}

export function MetricsView({
  metrics,
  range,
  onRangeChange,
  loading = false,
  error = "",
}: {
  metrics: MetricsResponse | null;
  range: MetricsRange;
  onRangeChange: (range: MetricsRange) => void;
  loading?: boolean;
  error?: string;
}) {
  const modelRows = Object.entries(metrics?.models ?? {}).sort(([a], [b]) => a.localeCompare(b));
  const toolRows = Object.entries(metrics?.tools ?? {}).sort(([a], [b]) => a.localeCompare(b));
  const calls = finiteNumber(metrics?.calls);
  const errorRate = finiteNumber(metrics?.error_rate);
  const overallSuccessRate = calls && calls > 0 && errorRate !== null ? 1 - errorRate : null;
  const promptTokens = finiteNumber(metrics?.token_usage?.prompt_tokens_total);
  const completionTokens = finiteNumber(metrics?.token_usage?.completion_tokens_total);
  const totalTokens = promptTokens === null && completionTokens === null
    ? null
    : (promptTokens ?? 0) + (completionTokens ?? 0);

  return <main className="page-panel metrics-panel" aria-labelledby="metrics-title">
    <header className="page-heading metrics-heading">
      <div>
        <div className="eyebrow">관리자 전용</div>
        <h1 id="metrics-title">서비스 지표</h1>
        <p>저장된 집계 데이터를 바탕으로 모델과 도구의 사용 현황을 확인합니다.</p>
      </div>
      <label className="metrics-range">
        <span>조회 기간</span>
        <select aria-label="조회 기간" value={range} onChange={event => onRangeChange(event.currentTarget.value as MetricsRange)}>
          <option value="7d">최근 7일</option>
          <option value="30d">최근 30일</option>
        </select>
      </label>
    </header>

    {error
      ? <p className="metrics-message metrics-error" role="alert">{error}</p>
      : loading
        ? <p className="metrics-message" role="status">지표를 불러오는 중입니다…</p>
        : !metrics
          ? <p className="metrics-message" role="status">표시할 지표가 없습니다.</p>
          : <>
            <section className="metrics-summary" aria-label="전체 요약">
              <article className="metrics-card"><span>모델 호출</span><strong>{formatCount(metrics.calls)}</strong><small>{range === "7d" ? "최근 7일" : "최근 30일"}</small></article>
              <article className="metrics-card"><span>전체 성공률</span><strong>{formatRate(overallSuccessRate)}</strong><small>성공 응답 비율</small></article>
              <article className="metrics-card"><span>전체 지연 p50 / p95</span><strong>{formatLatency(metrics.latency?.p50_ms)} / {formatLatency(metrics.latency?.p95_ms)}</strong><small>응답 시간</small></article>
              <article className="metrics-card"><span>토큰 합계</span><strong>{formatCount(totalTokens)}</strong><small>입력 {formatCount(promptTokens)} · 출력 {formatCount(completionTokens)}</small></article>
            </section>

            <section className="metrics-section" aria-labelledby="metrics-models-title">
              <div className="metrics-section-heading"><h2 id="metrics-models-title">모델별 지표</h2><span>{formatCount(modelRows.length)}개 모델</span></div>
              {modelRows.length
                ? <div className="metrics-table-scroll" role="region" aria-label="모델별 지표 표" tabIndex={0}>
                  <table className="metrics-table">
                    <thead><tr><th scope="col">모델</th><th scope="col">호출</th><th scope="col">지연 p50</th><th scope="col">지연 p95</th><th scope="col">입력 토큰</th><th scope="col">출력 토큰</th><th scope="col">성공률</th></tr></thead>
                    <tbody>{modelRows.map(([model, item]) => <tr key={model}>
                      <th scope="row">{model}</th>
                      <td>{formatCount(item?.calls)}</td>
                      <td>{formatLatency(item?.latency?.p50_ms)}</td>
                      <td>{formatLatency(item?.latency?.p95_ms)}</td>
                      <td>{formatCount(item?.token_usage?.prompt_tokens_total)}</td>
                      <td>{formatCount(item?.token_usage?.completion_tokens_total)}</td>
                      <td>{formatRate(item?.success_rate)}</td>
                    </tr>)}</tbody>
                  </table>
                </div>
                : <p className="metrics-empty">이 기간에 집계된 모델 지표가 없습니다.</p>}
            </section>

            <section className="metrics-section" aria-labelledby="metrics-tools-title">
              <div className="metrics-section-heading"><h2 id="metrics-tools-title">도구별 호출과 상태</h2><span>{formatCount(toolRows.length)}개 도구</span></div>
              {toolRows.length
                ? <div className="metrics-table-scroll" role="region" aria-label="도구별 지표 표" tabIndex={0}>
                  <table className="metrics-table">
                    <thead><tr><th scope="col">도구</th><th scope="col">호출</th><th scope="col">성공</th><th scope="col">성공률</th><th scope="col">상태별 호출</th></tr></thead>
                    <tbody>{toolRows.map(([tool, item]) => <tr key={tool}>
                      <th scope="row">{tool}</th>
                      <td>{formatCount(item?.calls)}</td>
                      <td>{formatCount(item?.successes)}</td>
                      <td>{formatRate(item?.success_rate)}</td>
                      <td>{formatStatuses(item?.statuses)}</td>
                    </tr>)}</tbody>
                  </table>
                </div>
                : <p className="metrics-empty">이 기간에 집계된 도구 호출이 없습니다.</p>}
            </section>
          </>}
  </main>;
}

export default function MetricsPanel({ role }: { role?: string }) {
  const [range, setRange] = useState<MetricsRange>("7d");
  const [metrics, setMetrics] = useState<MetricsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    if (role !== "admin") {
      setMetrics(null);
      setError("");
      setLoading(false);
      return () => { active = false; };
    }

    setMetrics(null);
    setError("");
    setLoading(true);
    fetchMetrics(range)
      .then(result => { if (active) setMetrics(result); })
      .catch(() => { if (active) setError("지표를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [role, range]);

  if (role !== "admin") return null;
  return <MetricsView metrics={metrics} range={range} onRangeChange={setRange} loading={loading} error={error} />;
}
