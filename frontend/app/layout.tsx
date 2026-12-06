import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "morrow — 개인 AI 비서",
  description: "대화, 문서, 기억, 승인 기반 일정을 위한 개인 작업 공간",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return <html lang="ko"><body>{children}</body></html>;
}
