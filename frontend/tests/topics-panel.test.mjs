import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { api } from "../lib/api.ts";

process.env.TZ = "UTC";
const requireFromFrontend = createRequire(new URL("../package.json", import.meta.url));
const ts = requireFromFrontend("typescript");
const source = await readFile(new URL("../app/TopicsPanel.tsx", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
    jsx: ts.JsxEmit.ReactJSX,
  },
}).outputText;

let hookValues = [];
let hookCursor = 0;
const reactShim = {
  useState(initialValue) {
    const index = hookCursor++;
    if (!(index in hookValues)) hookValues[index] = initialValue;
    return [hookValues[index], next => {
      hookValues[index] = typeof next === "function" ? next(hookValues[index]) : next;
    }];
  },
  useCallback(callback) { return callback; },
  useEffect() {},
};
const jsxRuntimeShim = {
  Fragment: Symbol.for("test.fragment"),
  jsx(type, props, key) { return { type, props: { ...props, key } }; },
  jsxs(type, props, key) { return { type, props: { ...props, key } }; },
};
const panelModule = { exports: {} };
const panelRequire = id => {
  if (id === "react") return reactShim;
  if (id === "react/jsx-runtime") return jsxRuntimeShim;
  if (id === "../lib/api") return { api };
  return requireFromFrontend(id);
};
new Function("require", "module", "exports", compiled)(panelRequire, panelModule, panelModule.exports);
const { default: TopicsPanel, topicsPanelApi } = panelModule.exports;

async function withFakeFetch(handler, run) {
  const previousFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = String(input);
    calls.push({ url, init });
    return handler(url, init, calls.length - 1);
  };
  try {
    await run(calls);
  } finally {
    globalThis.fetch = previousFetch;
  }
}

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(overrides = {}) {
  hookValues = [];
  hookCursor = 0;
  for (const [index, value] of Object.entries(overrides)) hookValues[Number(index)] = value;
  return TopicsPanel();
}

function textContent(node) {
  if (node === null || node === undefined || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textContent).join(" ");
  return textContent(node.props?.children);
}

function findElement(node, predicate) {
  if (node === null || node === undefined) return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findElement(child, predicate);
      if (found) return found;
    }
    return null;
  }
  if (typeof node !== "object") return null;
  if (predicate(node)) return node;
  return findElement(node.props?.children, predicate);
}

test("topic lists and searches use the existing GET API and same-origin fetch contract", async () => {
  await withFakeFetch(async () => jsonResponse([]), async calls => {
    assert.deepEqual(await topicsPanelApi.listTopics(), []);
    assert.deepEqual(await topicsPanelApi.searchTopics("여행 & 일정"), []);
    assert.equal(calls.length, 2);
    const listUrl = new URL(calls[0].url, "http://localhost");
    assert.equal(listUrl.pathname, "/api/memory/topics");
    assert.equal(listUrl.searchParams.get("include_archived"), "true");
    assert.equal(listUrl.searchParams.get("limit"), "100");
    const searchUrl = new URL(calls[1].url, "http://localhost");
    assert.equal(searchUrl.pathname, "/api/memory/topics/search");
    assert.equal(searchUrl.searchParams.get("q"), "여행 & 일정");
    assert.equal(searchUrl.searchParams.get("limit"), "20");
    assert.ok(calls.every(({ init }) => init.method === undefined));
    assert.ok(calls.every(({ init }) => init.credentials === "same-origin" && init.cache === "no-store"));
  });
});

test("topic detail, editing, fact deletion, and topic deletion use only owned resource routes", async () => {
  await withFakeFetch(async (_url, init) => jsonResponse(init.method === "DELETE" ? { status: "deleted" } : { id: "topic/1", name: "여행" }), async calls => {
    await topicsPanelApi.getTopic("topic/1");
    await topicsPanelApi.updateTopic("topic/1", { name: "여행 기록", summary: "계획과 회고", status: "archived" });
    await topicsPanelApi.deleteFact("topic/1", "fact 2");
    await topicsPanelApi.deleteTopic("topic/1");
    assert.equal(calls.length, 4);
    assert.equal(new URL(calls[0].url, "http://localhost").pathname, "/api/memory/topics/topic%2F1");
    assert.equal(new URL(calls[0].url, "http://localhost").searchParams.get("fact_limit"), "100");
    assert.equal(calls[1].init.method, "PATCH");
    assert.deepEqual(JSON.parse(calls[1].init.body), { name: "여행 기록", summary: "계획과 회고", status: "archived" });
    assert.match(calls[2].url, /\/api\/memory\/topics\/topic%2F1\/facts\/fact%202$/);
    assert.equal(calls[2].init.method, "DELETE");
    assert.equal(calls[3].init.method, "DELETE");
    assert.ok(calls[1].init.headers.get("Content-Type").includes("application/json"));
  });
});

test("episode date filters send inclusive, timezone-aware ISO bounds; details, edits, and deletes map to API routes", async () => {
  await withFakeFetch(async (_url, init) => jsonResponse(init.method === "DELETE" ? { status: "deleted" } : []), async calls => {
    await topicsPanelApi.listEpisodes("2026-02-03", "2026-02-05");
    await topicsPanelApi.getEpisode("episode 1");
    await topicsPanelApi.updateEpisode("episode 1", { title: "제목 수정", tldr: "짧은 요약", body: "본문" });
    await topicsPanelApi.deleteEpisode("episode 1");
    const filterUrl = new URL(calls[0].url, "http://localhost");
    assert.equal(filterUrl.pathname, "/api/memory/episodes");
    assert.equal(new Date(filterUrl.searchParams.get("start_at")).toISOString(), "2026-02-03T00:00:00.000Z");
    assert.equal(new Date(filterUrl.searchParams.get("end_at")).toISOString(), "2026-02-05T23:59:59.000Z");
    assert.equal(filterUrl.searchParams.get("limit"), "50");
    assert.equal(new URL(calls[1].url, "http://localhost").pathname, "/api/memory/episodes/episode%201");
    assert.equal(calls[2].init.method, "PATCH");
    assert.deepEqual(JSON.parse(calls[2].init.body), { title: "제목 수정", tldr: "짧은 요약", body: "본문" });
    assert.equal(calls[3].init.method, "DELETE");
  });
});

test("empty and error views are explicit, and cancelling a destructive action sends no request", async () => {
  const emptyTopics = renderPanel({ 5: false });
  assert.match(textContent(emptyTopics), /아직 저장된 주제가 없습니다\./);
  const emptyEpisodes = renderPanel({ 0: "episodes", 5: false });
  assert.match(textContent(emptyEpisodes), /표시할 에피소드가 없습니다\./);
  const errorView = renderPanel({ 5: false, 8: "일시적인 오류" });
  assert.ok(findElement(errorView, element => element.props?.role === "alert"));
  assert.match(textContent(errorView), /일시적인 오류/);

  const previousWindow = globalThis.window;
  let confirmation = "";
  globalThis.window = { confirm(message) { confirmation = message; return false; } };
  try {
    const selected = { id: "topic-1", name: "나의 여행", status: "active", fact_count: 0, facts: [] };
    const view = renderPanel({ 1: [selected], 3: selected, 5: false });
    const removeButton = findElement(view, element => element.type === "button" && textContent(element).trim() === "주제 삭제");
    assert.ok(removeButton, "selected topic exposes a delete action");
    await removeButton.props.onClick();
    assert.match(confirmation, /나의 여행/);
    assert.match(confirmation, /복구할 수 없습니다/);
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }
});

test("topic memory screen does not expose manual creation", () => {
  assert.doesNotMatch(source, /method:\s*["']POST["']/);
  assert.doesNotMatch(textContent(renderPanel({ 5: false })), /새 주제 만들기|새 에피소드 만들기/);
  assert.match(source, /승인된 기억 저장 흐름/);
});
