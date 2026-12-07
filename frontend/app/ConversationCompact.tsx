"use client";

import { useState } from "react";
import { api } from "@/lib/api";

type CompactResult = { status: "compacted" | "fallback" | "empty"; summary?: string | null; message_count?: number };

export default function ConversationCompact({ conversationId, onCompacted }: { conversationId: string | null; onCompacted?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  if (!conversationId) return null;
  async function compact() {
    setBusy(true);
    setStatus("");
    try {
      const result = await api<CompactResult>(`/api/conversations/${conversationId}/compact`, { method: "POST" });
      setStatus(result.status === "compacted" ? "대화를 요약했어요." : result.status === "empty" ? "압축할 대화가 아직 없어요." : "요약을 만들지 못해 최근 대화만 유지했어요.");
      onCompacted?.();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "대화를 압축하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <button type="button" className="secondary-btn" onClick={() => void compact()} disabled={busy} aria-label="대화 압축">
        {busy ? "압축 중…" : "대화 압축"}
      </button>
      {status && <span className="subtle-label" role="status">{status}</span>}
    </div>
  );
}
