import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const panelUrl = new URL("../app/MetricsPanel.tsx", import.meta.url);
const panelSource = await readFile(panelUrl, "utf8");

function loadPanel(api) {
  const { outputText } = ts.transpileModule(panelSource, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2020,
      esModuleInterop: true,
    },
  });
  const module = { exports: {} };
  const localRequire = createRequire(panelUrl);
  const mockedRequire = specifier => specifier === "@/lib/api" ? { api } : localRequire(specifier);
  new Function("require", "module", "exports", outputText)(mockedRequire, module, module.exports);
  return module.exports;
}

test("renders model latency, tokens, success rates, and tool statuses from fake metrics", () => {
  const panel = loadPanel(async () => ({}));
  const html = renderToStaticMarkup(createElement(panel.MetricsView, {
    metrics: {
      range: "7d",
      calls: 3,
      latency: { p50_ms: 80, p95_ms: 150 },
      token_usage: { prompt_tokens_total: 120, completion_tokens_total: 60 },
      error_rate: 1 / 3,
      models: {
        "chat-model": {
          calls: 2,
          latency: { p50_ms: 50, p95_ms: 110 },
          token_usage: { prompt_tokens_total: 100, completion_tokens_total: 50 },
          successes: 2,
          success_rate: 1,
        },
        "search-model": {
          calls: 1,
          latency: { p50_ms: 150, p95_ms: 150 },
          token_usage: { prompt_tokens_total: 20, completion_tokens_total: 10 },
          successes: 0,
          success_rate: 0,
        },
      },
      tools: {
        "calendar.create": { calls: 2, successes: 1, success_rate: 0.5, statuses: { ok: 1, failed: 1 } },
      },
    },
    range: "7d",
    onRangeChange() {},
  }));

  assert.match(html, /모델별 지표/);
  assert.match(html, /chat-model/);
  assert.match(html, /search-model/);
  assert.match(html, /50 ms/);
  assert.match(html, /110 ms/);
  assert.match(html, /100%/);
  assert.match(html, /calendar\.create/);
  assert.match(html, /failed 1/);
  assert.match(html, /최근 7일/);
});

test("empty and partial metric responses render safe placeholders", () => {
  const panel = loadPanel(async () => ({}));
  const emptyHtml = renderToStaticMarkup(createElement(panel.MetricsView, {
    metrics: {}, range: "30d", onRangeChange() {},
  }));
  assert.match(emptyHtml, /이 기간에 집계된 모델 지표가 없습니다/);
  assert.match(emptyHtml, /이 기간에 집계된 도구 호출이 없습니다/);
  assert.match(emptyHtml, /—/);

  const partialHtml = renderToStaticMarkup(createElement(panel.MetricsView, {
    metrics: { models: { "sparse-model": { calls: 1, latency: { p50_ms: 12.4 } } } },
    range: "30d",
    onRangeChange() {},
  }));
  assert.match(partialHtml, /sparse-model/);
  assert.match(partialHtml, /12 ms/);
  assert.match(partialHtml, /최근 30일/);
});

test("range-specific fetch uses the matching admin metrics query", async () => {
  const calls = [];
  const response = { range: "30d", models: {} };
  const panel = loadPanel(async path => { calls.push(path); return response; });
  assert.strictEqual(await panel.fetchMetrics("30d"), response);
  assert.deepEqual(calls, ["/api/admin/metrics?range=30d"]);
});

test("non-admin users render no metrics content and trigger no request", () => {
  const calls = [];
  const panel = loadPanel(async path => { calls.push(path); return {}; });
  const html = renderToStaticMarkup(createElement(panel.default, { role: "user" }));
  assert.equal(html, "");
  assert.deepEqual(calls, []);
});
