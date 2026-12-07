import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import MarkdownMessage from "../lib/MarkdownMessage.mjs";

function render(content) {
  return renderToStaticMarkup(React.createElement(MarkdownMessage, { content }));
}

test("assistant GFM tables render as accessible HTML tables", () => {
  const markdown = [
    "| 항목 | 상태 |",
    "| --- | --- |",
    "| 표 렌더링 | 완료 |",
  ].join("\n");

  const html = render(markdown);

  assert.match(html, /<div[^>]*class="markdown-table-scroll"[^>]*role="region"/);
  assert.match(html, /<table>/);
  assert.match(html, /<thead>/);
  assert.match(html, /<tbody>/);
  assert.match(html, /<th>항목<\/th>/);
  assert.match(html, /<td>표 렌더링<\/td>/);
  assert.doesNotMatch(html, /\| --- \|/);
});

test("raw HTML in assistant Markdown is rendered as text, not executable markup", () => {
  const html = render("<script>alert('xss')</script>");

  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
});
