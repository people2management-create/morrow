import { useEffect, useState } from "react";

export type FeatureTabId = "tasks" | "topics" | "metrics" | "channels" | "subagents";
export type FeatureTabAvailability = Record<FeatureTabId, boolean>;

export type FeatureTabDefinition = {
  id: FeatureTabId;
  label: string;
  icon: string;
  probePath: string;
};

export const FEATURE_TABS: FeatureTabDefinition[] = [
  { id: "tasks", label: "백그라운드 작업", icon: "agents", probePath: "/api/tasks" },
  { id: "topics", label: "주제별 기억", icon: "memory", probePath: "/api/memory/topics" },
  { id: "metrics", label: "관리자 지표", icon: "settings", probePath: "/api/admin/metrics?range=7d" },
  { id: "channels", label: "메신저", icon: "chat", probePath: "/api/channels/status" },
  { id: "subagents", label: "서브에이전트", icon: "agents", probePath: "/api/subagents/status" },
];

const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "").replace(/\/$/, "");
const hiddenAvailability: FeatureTabAvailability = { tasks: false, topics: false, metrics: false, channels: false, subagents: false };
const sessionProbeCache = new Map<string, Promise<FeatureTabAvailability>>();

export function clearFeatureTabAvailabilityCache(): void {
  sessionProbeCache.clear();
}

export function probeFeatureTabs(
  sessionId: string,
  fetcher: typeof fetch = fetch,
): Promise<FeatureTabAvailability> {
  const cached = sessionProbeCache.get(sessionId);
  if (cached) return cached;

  const probe = Promise.all(FEATURE_TABS.map(async tab => {
    try {
      const response = await fetcher(`${API_BASE}${tab.probePath}`, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
      });
      return [tab.id, response.status === 200] as const;
    } catch {
      return [tab.id, false] as const;
    }
  })).then(results => Object.fromEntries(results) as FeatureTabAvailability);

  sessionProbeCache.set(sessionId, probe);
  return probe;
}

export function useFeatureTabAvailability(sessionId: string | null): FeatureTabAvailability {
  const [availability, setAvailability] = useState<FeatureTabAvailability>(hiddenAvailability);

  useEffect(() => {
    let active = true;
    setAvailability(hiddenAvailability);
    if (!sessionId) return () => { active = false; };

    void probeFeatureTabs(sessionId).then(result => {
      if (active) setAvailability(result);
    });
    return () => { active = false; };
  }, [sessionId]);

  return availability;
}
