"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";

type CompactResult = {
  status: "compacted" | "unchanged" | "unavailable";
  summarized_messages: number;
};

export default function ContextCompaction({ conversationId }: { conversationId: string | null }) {
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");

  useEffect(() => {
    setStatus("");
    setBusy(false);
  }, [conversationId]);

  async function compact() {
    if (!conversationId || busy) return;
    setBusy(true);
    setStatus("오래된 대화를 요약하고 있어요…");
    try {
      const result = await api<CompactResult>(
        `/api/conversations/${encodeURIComponent(conversationId)}/compact`,
        { method: "POST" },
      );
      if (result.status === "compacted") {
        setStatus(`오래된 대화 ${result.summarized_messages}개를 요약했어요. 이후 답변에 참고합니다.`);
      } else if (result.status === "unchanged") {
        setStatus("요약할 오래된 대화가 없습니다.");
      } else {
        setStatus("요약을 만들지 못했습니다. 최근 대화는 그대로 유지됩니다.");
      }
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "대화를 압축하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  }

  return <div style={{ display: "flex", alignItems: "center", justifyContent: "flex-end", gap: 10, flexWrap: "wrap", marginTop: 10 }}>
    <button type="button" className="secondary-btn" disabled={!conversationId || busy} onClick={() => void compact()}>
      {busy ? "압축 중…" : "대화 압축"}
    </button>
    {status && <span role="status" aria-live="polite" style={{ color: "#777986", fontSize: 12 }}>{status}</span>}
  </div>;
}
