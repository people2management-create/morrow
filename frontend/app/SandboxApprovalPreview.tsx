"use client";

import type { Approval } from "@/lib/api";

type Props = {
  item: Approval;
  onDecision: (id: string, decision: "approve" | "reject") => void;
};

function displayValue(value: unknown, fallback = "—"): string {
  if (typeof value === "string" && value.trim()) return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return fallback;
}

function previewText(value: string, maxBytes = 2048): string {
  return new TextDecoder().decode(new TextEncoder().encode(value).slice(0, maxBytes));
}

export default function SandboxApprovalPreview({ item, onDecision }: Props) {
  const payload = item.payload || {};
  const code = typeof payload.code === "string" ? payload.code : "";
  const language = payload.language === "javascript" ? "JavaScript" : "Python";
  const codePreview = previewText(code);
  const files = Array.isArray(payload.files)
    ? payload.files.filter((file): file is Record<string, unknown> => Boolean(file) && typeof file === "object")
    : [];
  const stdout = typeof item.result?.stdout === "string" ? item.result.stdout : "";
  const stderr = typeof item.result?.stderr === "string" ? item.result.stderr : "";
  const message = typeof item.result?.message === "string" ? item.result.message : "";
  const statusLabel = item.status === "pending"
    ? "승인 대기"
    : item.status === "processing"
      ? "처리 중"
      : item.status === "approved"
        ? "실행 완료"
        : item.status === "failed"
          ? "실행 실패"
          : item.status === "expired"
            ? "만료됨"
            : "거절됨";

  return <article className="approval-card">
    <div className="approval-header">
      <span className={item.status === "pending" ? "pending-pill" : `approval-state-pill ${item.status}`}>
        {item.status === "pending" && <i />}{statusLabel}
      </span>
      <span className="approval-kind">코드 실행 · {language}</span>
    </div>
    <h3>샌드박스 코드 실행</h3>
    <p className="approval-state-note">승인 전에는 코드가 실행되지 않습니다. 승인하면 제한된 임시 컨테이너에서 한 번 실행합니다.</p>
    <div className="approval-details">
      <div><span>시간 제한</span><strong>{displayValue(payload.timeout_s)}초</strong></div>
      <div><span>메모리</span><strong>{displayValue(payload.memory)}</strong></div>
      <div><span>CPU</span><strong>{displayValue(payload.cpus)} 코어</strong></div>
      <div><span>프로세스 제한</span><strong>{displayValue(payload.pids_limit)}</strong></div>
      <div><span>출력 상한</span><strong>{displayValue(payload.output_bytes)}B (stdout·stderr 합산)</strong></div>
      <div><span>네트워크</span><strong>{displayValue(payload.network)}</strong></div>
      <div><span>실행 이미지</span><strong>{displayValue(payload.image)}</strong></div>
      {files.length > 0 && <div className="approval-detail-wide">
        <span>입력 파일 내용 · 각 파일 앞 2KiB</span>
        {files.map((file, index) => {
          const path = displayValue(file.path, `파일 ${index + 1}`);
          const content = typeof file.content === "string" ? file.content : "";
          const size = new TextEncoder().encode(content).length;
          return <details key={`${path}-${index}`}>
            <summary style={{ cursor: "pointer", marginTop: 8 }}>{path} · {size.toLocaleString()}B</summary>
            <pre style={{ maxHeight: 220, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#171923", color: "#f4f4f7", fontSize: 12, lineHeight: 1.55 }}><code>{previewText(content) || "(빈 파일)"}</code></pre>
            {size > 2048 && <details>
              <summary style={{ cursor: "pointer", marginTop: 8 }}>전체 파일 보기</summary>
              <pre style={{ maxHeight: 320, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#171923", color: "#f4f4f7", fontSize: 12, lineHeight: 1.55 }}><code>{content}</code></pre>
            </details>}
          </details>;
        })}
      </div>}
    </div>
    <div className="approval-detail-wide">
      <span>실행 코드 · 앞 2KiB</span>
      <pre style={{ maxHeight: 260, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#171923", color: "#f4f4f7", fontSize: 12, lineHeight: 1.55 }}><code>{codePreview || "(코드 없음)"}</code></pre>
      {new TextEncoder().encode(code).length > 2048 && <details>
        <summary style={{ cursor: "pointer", marginTop: 8 }}>전체 코드 보기 ({code.length.toLocaleString()}자)</summary>
        <pre style={{ maxHeight: 360, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#171923", color: "#f4f4f7", fontSize: 12, lineHeight: 1.55 }}><code>{code}</code></pre>
      </details>}
    </div>
    {typeof payload.code_sha256 === "string" && <div className="approval-boundary"><span className="info-mark">#</span><span>코드 SHA-256: <code>{payload.code_sha256}</code></span></div>}
    <div className="approval-boundary"><span className="info-mark">i</span><span>승인 ID: <code>{item.id}</code> · 루트 파일 시스템은 읽기 전용, 컨테이너는 실행 뒤 제거됩니다.</span></div>
    {item.influenced_by_untrusted && <div className="approval-boundary"><span className="info-mark">!</span><span><strong>외부 콘텐츠의 영향 가능성</strong> · 이 실행 요청은 비신뢰 콘텐츠를 읽은 대화에서 만들어졌습니다. 코드를 특히 주의해서 확인해 주세요.</span></div>}
    {item.status === "processing" && <p className="approval-state-note">실행 중입니다. 중복 실행을 막기 위해 요청을 다시 제출하지 않습니다.</p>}
    {item.status === "failed" && <p className="approval-state-note failed">{message || "샌드박스에서 코드를 실행하지 못했습니다."}</p>}
    {item.status === "approved" && <>
      <p className="approval-state-note">{message || "실행이 끝났습니다."} · 종료 코드 {displayValue(item.result?.exit_code, "알 수 없음")} · {displayValue(item.result?.duration_ms, "0")}ms{item.result?.timed_out === true ? " · 시간 초과" : ""}{item.result?.truncated === true ? " · 출력이 잘렸습니다" : ""}</p>
      {stdout && <pre style={{ maxHeight: 320, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#f7f7fa", color: "#272833", fontSize: 12, lineHeight: 1.55 }}><code>{stdout}</code></pre>}
      {stderr && <div className="approval-detail-wide"><span>표준 오류</span><pre style={{ maxHeight: 240, overflow: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", padding: 12, borderRadius: 8, background: "#f7f7fa", color: "#272833", fontSize: 12, lineHeight: 1.55 }}><code>{stderr}</code></pre></div>}
    </>}
    {item.status === "pending" && <div className="approval-actions">
      <button className="secondary-btn" onClick={() => onDecision(item.id, "reject")}>거절</button>
      <button className="approve-btn" onClick={() => onDecision(item.id, "approve")}>승인 후 실행</button>
    </div>}
  </article>;
}
