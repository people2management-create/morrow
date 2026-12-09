import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const panelUrl = new URL("../app/SubagentsStatus.tsx", import.meta.url);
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

test("a 404 status endpoint hides the panel entirely", async () => {
  const calls = [];
  const api = async path => {
    calls.push(path);
    throw new Error("요청에 실패했습니다 (404)");
  };
  const panel = loadPanel(api);

  assert.equal(await panel.fetchSubagentStatus(), null);
  assert.deepEqual(calls, ["/api/subagents/status"]);
  assert.equal(renderToStaticMarkup(createElement(panel.SubagentsStatusView, { status: null })), "");
});

test("network and permission errors also hide the panel", async () => {
  const panel = loadPanel(async () => { throw new Error("offline"); });
  assert.equal(await panel.fetchSubagentStatus(), null);
  const forbidden = loadPanel(async () => { throw new Error("요청에 실패했습니다 (403)"); });
  assert.equal(await forbidden.fetchSubagentStatus(), null);
});

test("a 200 status shows the active state and the server limits", async () => {
  const status = {
    enabled: true,
    limits: {
      max_concurrency: 1,
      max_per_turn: 3,
      max_steps: 4,
      max_tokens: 4000,
      timeout_seconds: 120,
      effective_child_timeout_seconds: 118,
      turn_budget_seconds: 300,
      summary_max_chars: 4000,
      max_depth: 1,
    },
  };
  const panel = loadPanel(async () => status);
  assert.deepEqual(await panel.fetchSubagentStatus(), status);

  const html = renderToStaticMarkup(createElement(panel.SubagentsStatusView, { status }));
  assert.match(html, /서브에이전트 켜짐/);
  assert.match(html, /동시 실행/);
  assert.match(html, /1개/);
  assert.match(html, /턴당 호출/);
  assert.match(html, /3회/);
  assert.match(html, /4단계/);
  assert.match(html, /4,000토큰/);
  assert.match(html, /자식 시간 상한/);
  assert.match(html, /118초/);
  assert.match(html, /턴 예산/);
  assert.match(html, /300초/);
  assert.match(html, /4,000자/);
});

test("missing limits render placeholders instead of invented values", () => {
  const panel = loadPanel(async () => ({}));
  const html = renderToStaticMarkup(createElement(panel.SubagentsStatusView, { status: { enabled: true } }));
  assert.match(html, /서브에이전트 켜짐/);
  assert.match(html, /—/);
  assert.doesNotMatch(html, /undefined|NaN|Infinity/);

  const off = renderToStaticMarkup(createElement(panel.SubagentsStatusView, { status: { enabled: false } }));
  assert.match(off, /서브에이전트 꺼짐/);
});

test("the mounted component stays hidden until the endpoint answers 200", () => {
  const panel = loadPanel(async () => ({ enabled: true, limits: {} }));
  assert.equal(renderToStaticMarkup(createElement(panel.default)), "");
});
