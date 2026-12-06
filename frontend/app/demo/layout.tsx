import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Morrow 미리보기",
  description: "계정 없이 살펴보는 Morrow 개인 AI 비서 화면 미리보기",
};

export default function DemoLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return children;
}
