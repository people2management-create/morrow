"use client";
import { FormEvent, useEffect, useState } from "react";
import { api } from "@/lib/api";

type Server = { id: string; name: string; transport: string; url?: string | null; enabled: boolean; confirmed: boolean; allowed_tools: string[] };
export default function McpSettings() {
  const [servers, setServers] = useState<Server[]>([]);
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function load() { try { setServers(await api<Server[]>("/api/mcp/servers")); } catch (err) { setError(err instanceof Error ? err.message : "MCP 설정을 불러오지 못했습니다."); } }
  useEffect(() => { void load(); }, []);
  async function add(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError("");
    try { await api("/api/mcp/servers", { method: "POST", body: JSON.stringify({ name, url, transport: "streamable_http", enabled: true, confirmed: false, allowed_tools: [] }) }); setName(""); setUrl(""); await load(); }
    catch (err) { setError(err instanceof Error ? err.message : "MCP 서버를 저장하지 못했습니다."); } finally { setBusy(false); }
  }
  async function remove(id: string) { try { await api(`/api/mcp/servers/${id}`, { method: "DELETE" }); await load(); } catch (err) { setError(err instanceof Error ? err.message : "MCP 서버를 삭제하지 못했습니다."); } }
  return <div className="settings-section"><div className="section-title-row"><div><h2>MCP 도구</h2><span>기본값은 꺼져 있으며 외부 도구는 항상 승인 후 호출됩니다.</span></div></div>
    <form className="settings-card" onSubmit={add}><div className="settings-card-copy"><label className="field-label">서버 이름<input required value={name} onChange={e => setName(e.target.value)} placeholder="예: 사내 지식 도구" /></label><label className="field-label">Streamable HTTP URL<input required type="url" value={url} onChange={e => setUrl(e.target.value)} placeholder="https://…" /></label></div><button className="secondary-btn" disabled={busy}>서버 추가</button></form>
    {error && <div className="inline-error" role="alert">{error}</div>}
    {servers.map(server => <div className="settings-card" key={server.id}><div className="settings-card-copy"><strong>{server.name}</strong><span>{server.url || "stdio"} · {server.enabled ? "활성" : "비활성"} · 허용 도구 {server.allowed_tools.length || "전체"}</span></div><button type="button" className="danger-btn" onClick={() => void remove(server.id)}>삭제</button></div>)}
    {!servers.length && <div className="empty-state compact"><strong>등록된 MCP 서버가 없습니다</strong><span>MCP_ENABLED=1로 켠 뒤 확인한 서버를 추가하세요.</span></div>}
  </div>;
}
