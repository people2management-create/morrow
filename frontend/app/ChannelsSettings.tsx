"use client";

import { useEffect, useState } from "react";
import { api, formatDate } from "@/lib/api";

type ChannelLink = { id: string; created_at: string };
type ChannelStatus = {
  enabled: boolean;
  mode: "poll" | "webhook";
  bot_configured: boolean;
  webhook_configured: boolean;
  links: ChannelLink[];
};
type PairingCode = { code: string; expires_at: string; expires_in_seconds: number };

function messageOf(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export default function ChannelsSettings() {
  const [status, setStatus] = useState<ChannelStatus | null>(null);
  const [pairing, setPairing] = useState<PairingCode | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let active = true;
    void api<ChannelStatus>("/api/channels/status")
      .then((value) => { if (active) setStatus(value); })
      .catch((cause: unknown) => { if (active) setError(messageOf(cause, "메신저 설정을 불러오지 못했습니다.")); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  async function issueCode() {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const value = await api<PairingCode>("/api/channels/pairing", { method: "POST" });
      setPairing(value);
      setNotice("코드를 발급했습니다. 아래 코드를 텔레그램 봇과의 개인 대화에 입력하세요.");
    } catch (cause) {
      setError(messageOf(cause, "페어링 코드를 발급하지 못했습니다."));
    } finally {
      setBusy(false);
    }
  }

  async function copyCode() {
    if (!pairing) return;
    try {
      await navigator.clipboard.writeText(`/pair ${pairing.code}`);
      setNotice("/pair 명령을 복사했습니다. 텔레그램 봇의 개인 대화에 붙여 넣으세요.");
      setError("");
    } catch {
      setError("복사할 수 없습니다. 코드를 직접 선택해 복사해 주세요.");
    }
  }

  async function removeLink(link: ChannelLink) {
    if (typeof window !== "undefined" && !window.confirm("텔레그램 연결을 해제할까요? 기존 대화 기록은 삭제되지 않습니다.")) return;
    setRemovingId(link.id);
    setError("");
    setNotice("");
    try {
      await api<void>(`/api/channels/links/${encodeURIComponent(link.id)}`, { method: "DELETE" });
      const next = await api<ChannelStatus>("/api/channels/status");
      setStatus(next);
      setNotice("텔레그램 연결을 해제했습니다. 기존 대화 기록은 그대로 보존됩니다.");
    } catch (cause) {
      setError(messageOf(cause, "텔레그램 연결을 해제하지 못했습니다."));
    } finally {
      setRemovingId(null);
    }
  }

  const modeLabel = status?.mode === "poll" ? "poll (별도 worker 실행 필요)" : "webhook";

  return <main className="page-panel" aria-labelledby="channels-heading">
    <header className="section-title-row">
      <div>
        <h1 id="channels-heading">메신저 채널</h1>
        <span>텔레그램 개인 대화를 웹 앱 계정에 안전하게 연결합니다.</span>
      </div>
      <button type="button" className="secondary-btn" onClick={() => { void issueCode(); }} disabled={loading || busy || !status?.bot_configured}>
        {busy ? "발급 중…" : pairing ? "새 코드 발급" : "연결 코드 발급"}
      </button>
    </header>

    {error && <p className="inline-error" role="alert">{error}</p>}
    {notice && <p className="info-banner" role="status">{notice}</p>}
    {loading && <p role="status">메신저 설정을 불러오는 중…</p>}

    {!loading && status && <>
      <section className="settings-section" aria-label="텔레그램 상태">
        <div className="settings-card">
          <div className="integration-badge" aria-hidden="true">T</div>
          <div className="settings-card-copy">
            <strong>텔레그램 봇</strong>
            <span role="status">{status.bot_configured ? `봇 설정됨 · ${modeLabel}` : "봇 토큰이 준비되지 않았습니다. 운영자 설정이 필요합니다."}</span>
            {status.mode === "webhook" && <span>{status.webhook_configured ? "Webhook secret 설정됨" : "Webhook secret 미설정"}</span>}
          </div>
        </div>
      </section>

      {pairing && <section className="settings-section" aria-label="일회용 연결 코드">
        <div className="settings-card">
          <div className="settings-card-copy">
            <strong>일회용 페어링 코드</strong>
            <code className="channel-pairing-code">{pairing.code}</code>
            <span>만료 시각: {formatDate(pairing.expires_at, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })} · 한 번만 사용할 수 있습니다.</span>
            <span>텔레그램 봇의 개인 대화에서 다음 명령을 보내세요.</span>
            <code>/pair {pairing.code}</code>
          </div>
          <button type="button" className="secondary-btn" onClick={() => { void copyCode(); }}>명령 복사</button>
        </div>
      </section>}

      <section className="settings-section" aria-labelledby="channel-links-heading">
        <div className="section-title-row"><div><h2 id="channel-links-heading">연결된 대화</h2><span>{status.links.length}개 · 텔레그램 채팅 ID는 표시하지 않습니다.</span></div></div>
        {status.links.length === 0
          ? <p className="muted" role="status">아직 연결된 텔레그램 대화가 없습니다.</p>
          : status.links.map((link) => <div className="settings-card" key={link.id}>
            <div className="integration-badge" aria-hidden="true">T</div>
            <div className="settings-card-copy"><strong>텔레그램 개인 대화</strong><span>연결: {formatDate(link.created_at)}</span></div>
            <button type="button" className="secondary-btn" disabled={removingId !== null} onClick={() => { void removeLink(link); }}>
              {removingId === link.id ? "해제 중…" : "연결 해제"}
            </button>
          </div>)}
      </section>
      <p className="info-banner"><span className="info-mark">i</span>승인이 필요한 작업은 텔레그램에서 실행되지 않습니다. 웹 앱에서 요청 내용을 확인해 주세요.</p>
    </>}
  </main>;
}
