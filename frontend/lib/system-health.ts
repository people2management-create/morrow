export type SystemHealth = {
  model_reachable: boolean;
  search_reachable: boolean;
  embeddings_reachable: boolean;
  vector_store_available: boolean;
  image_generation_configured?: boolean;
};

export function isApiConnected(health: SystemHealth | null): boolean {
  return health !== null;
}

export function systemStatusText(health: SystemHealth | null): string {
  if (!health) return "API 연결 확인";
  return health.model_reachable ? "AI 연결됨" : "데모 모드";
}
