const LEGACY_SESSION_TOKEN_KEY = "personal-agent-token";

export function clearLegacySessionToken(): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(LEGACY_SESSION_TOKEN_KEY);
  } catch {
    // Storage may be unavailable in restricted browser contexts; cookie auth still works.
  }
}
