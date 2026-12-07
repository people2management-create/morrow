"use client";

type Preview = {
  language?: string;
  code_hash?: string;
  code_preview?: string;
  limits?: { timeout_s?: number; memory?: string; network?: string };
  influenced_by_untrusted?: boolean;
};

export default function CodeApprovalPreview({ preview }: { preview: Preview }) {
  const limits = preview.limits || {};
  return <div className="approval-boundary" aria-label="코드 실행 미리보기">
    <span className="info-mark">{preview.language || "코드"}</span>
    <span>
      <strong>실행 전 미리보기</strong> · 언어: {preview.language || "알 수 없음"}
      {preview.code_hash && <> · 해시: <code>{preview.code_hash.slice(0, 16)}…</code></>}
      {limits.timeout_s !== undefined && <> · 시간 {limits.timeout_s}초</>}
      {limits.memory && <> · 메모리 {limits.memory}</>}
      {limits.network && <> · 네트워크 {limits.network}</>}
      {preview.influenced_by_untrusted && <> · 외부 내용 영향 가능성</>}
      {preview.code_preview && <pre style={{ whiteSpace: "pre-wrap", margin: "8px 0 0", maxHeight: 120, overflow: "auto" }}>{preview.code_preview}</pre>}
    </span>
  </div>;
}
